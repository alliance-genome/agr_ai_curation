# Configuration Directory

This directory contains the deployment override files that seed the modular AGR
AI Curation runtime. In a standard standalone install, these files are
materialized under `~/.agr_ai_curation/runtime/config/`, while package-owned
agents and tool bindings load from `~/.agr_ai_curation/runtime/packages/`.

Public customization path:

- Edit runtime config under `~/.agr_ai_curation/runtime/config/`.
- Add custom agents and tools through a package under
  `~/.agr_ai_curation/runtime/packages/<your-package>/`.
- Add domain packs through a package under
  `~/.agr_ai_curation/runtime/packages/<your-package>/domain_packs/` when the
  customization changes curatable object semantics, validation policy, or
  export/submission behavior.
- Do not rely on repo-local `config/agents/` or `backend/src/...` edits as the
  customization path for an installed deployment.

Repository-development note:

- The repo-local `config/` tree carries installer-seeded defaults. Source
  Compose explicitly mounts it at `/runtime/config`, so `config/agents/` is an
  intentional development override rather than an implicitly discovered
  source mirror.
- Generic shipped agents live under `packages/core/agents/`; Alliance
  specialists live under `packages/alliance/agents/`. Package manifests are
  authoritative for both profiles.
- `config/agents/supervisor/` is the source checkout's intentional supervisor
  override. Standalone deployments can create the same override under
  `~/.agr_ai_curation/runtime/config/agents/`.
- Domain-pack metadata lives with packages. In this source checkout, Alliance
  packs live under `packages/alliance/domain_packs/`; core provider-neutral
  tests also use fixtures under `backend/tests/fixtures/domain_packs/`.
- `config/models.yaml`, `config/providers.yaml`,
  `config/tool_policy_defaults.yaml`, and `config/tool_loading.yaml` remain
  aligned with `packages/core/config/`.
- Package-profile override templates live with their packages. The installer
  writes the selected template to `runtime/config/overrides.yaml` instead of
  copying the source checkout's Alliance-profile selection into every install.
  The source checkout keeps an Alliance selection because its Compose profile
  mounts both shipped packages.

## Directory Structure

```
config/
├── README.md                    # This file
├── groups.yaml                  # Group/organization mappings (from .example)
├── connections.yaml             # External service connections (from .example)
├── providers.yaml               # LLM runtime provider definitions
├── models.yaml                  # LLM model catalog overrides
├── tool_policy_defaults.yaml    # Tool policy default overrides
├── tool_loading.yaml            # Per-runtime hosted tool-search loading policy
├── overrides.yaml               # Source checkout's core + Alliance selections
├── maintenance_message.txt      # Optional maintenance banner content
├── groups.yaml.example          # Template for groups configuration
├── connections.yaml.example     # Template for connections configuration
└── agents/                      # Explicit source-development overrides
    ├── README.md               # Agent configuration guide
    ├── _examples/              # Template agents (not loaded)
    │   └── basic_agent/        # Example agent structure
    └── [your_agent]/           # Source-development agent bundles
```

Package directories may also contain `domain_packs/`. Domain packs are not
deployment overrides in `config/`; they are package-owned contracts that define
envelope object types, field paths, validators, source/provider refs,
review-row display metadata, and export/submission policy.

## Quick Start

### Standalone install

The installer seeds the runtime config for you. After
`scripts/install/install.sh` completes, edit the installed files directly:

1. Review `~/.agr_ai_curation/runtime/config/groups.yaml`.
2. Review `~/.agr_ai_curation/runtime/config/connections.yaml`.
3. If needed, override packaged provider/model/tool policy defaults in:
   - `~/.agr_ai_curation/runtime/config/providers.yaml`
   - `~/.agr_ai_curation/runtime/config/models.yaml`
   - `~/.agr_ai_curation/runtime/config/tool_policy_defaults.yaml`
4. Review `~/.agr_ai_curation/runtime/config/overrides.yaml` when changing the
   installed package profile or adding conflicting tool/prompt exports.

Stage 2 recognizes the unmodified shipped core and Alliance override templates.
If the installed `overrides.yaml` contains operator changes, every Stage 2
rerun refuses to replace it, including reruns for key rotation or reranker
configuration. Preserve and move that file aside, rerun the stage to write the
requested profile template, and then merge the operator-owned entries into the
new template.

### Source development

For repo-local development of the shipped defaults:

1. **Copy example files:**
   ```bash
   cp config/groups.yaml.example config/groups.yaml
   cp config/connections.yaml.example config/connections.yaml
   ```

2. **Configure your groups** in `groups.yaml`:
   - Map your identity provider groups to internal group IDs
   - These group IDs are used in agent group rules

3. **Configure your connections** in `connections.yaml`:
   - Set up database connections
   - Configure external API endpoints
   - Define health check parameters

4. **Edit package-owned bundles** under `packages/core/agents/` or
   `packages/alliance/agents/`. Use `config/agents/` only for an intentional
   source-development override.

## Configuration Files

### groups.yaml

Maps external identity-provider groups/roles to internal group IDs used by the system.

```yaml
identity_provider:
  type: "oidc"
  group_claim: "groups"

groups:
  FB:
    name: "FlyBase"
    description: "Drosophila melanogaster curation team"
    species: "Drosophila melanogaster"
    taxon: "NCBITaxon:7227"
    provider_groups:
      - "flybase-curators"
      - "flybase-admins"
```

Required fields:
- `identity_provider.type` (e.g., `oidc`, `cognito`)
- `identity_provider.group_claim` (JWT claim containing groups)
- `groups.<GROUP_ID>.provider_groups` (list of external group names)

Note:
- Legacy `cognito_groups` is no longer supported in `groups.yaml`.
- `AUTH_PROVIDER` (environment variable) selects the active auth backend.
- `identity_provider.*` in `groups.yaml` controls group-claim extraction metadata and should align with your token claims.

The internal group ID key (for example, `FB`) is used to match group-specific
rules in agent bundles, whether they live in a runtime package
(`runtime/packages/<package>/agents/<agent>/group_rules/[group_id].yaml`) or an
explicit runtime override (`runtime/config/agents/<agent>/group_rules/`).
File-backed runtime prompt overrides or active group-rule overrides
automatically bypass validation fast-path screening and route to the ordinary
validator.

### connections.yaml

Defines connections to external services with health check configuration.

```yaml
databases:
  primary:
    type: postgresql
    host: "${DB_HOST:-localhost}"
    # ... connection settings
    health_check:
      enabled: true
      query: "SELECT 1"
```

Supports environment variable substitution using `${VAR}` or `${VAR:-default}` syntax.

Deployments may keep organization-specific services outside this repository by
setting `CONNECTIONS_CONFIG_OVERLAY_PATH` to a YAML file with the same shape.
The overlay is deep-merged over the base file, so it can add services or replace
only selected nested fields. Secret values should still come from environment
variables or a secret manager rather than the overlay itself.

Each service may also set an explicit `public_label` (a static, non-sensitive
curator-facing label). The unauthenticated `GET /api/health/connections` banner
route projects only `public_label` for unhealthy services and never exposes
free-form diagnostic `description` strings, URLs, hostnames, ports, raw errors,
or internal service IDs. Services without an explicit `public_label` still
affect the overall `status` (`degraded` / `unhealthy`) without being named
publicly.

PostgreSQL services may declare `credentials.url_env_var` as the name of an
explicit full-URL environment override. When set, that environment value takes
priority over the service URL and configured credential source; health checks
and domain clients resolve it through the same PostgreSQL resolver.

### providers.yaml

Defines deployment override entries for LLM runtime providers used by agent execution.

```yaml
providers:
  openai:
    driver: openai_native
    api_key_env: OPENAI_API_KEY
    base_url_env: OPENAI_BASE_URL
    api_mode: responses
    default_for_runner: true
    supports:
      parallel_tool_calls: true
      tool_search: true

  org_custom:
    driver: openai_compatible
    api_key_env: ORG_CUSTOM_API_KEY
    base_url_env: ORG_CUSTOM_BASE_URL
    default_base_url: https://api.example.com/openai/v1
    api_mode: chat_completions
    supports:
      parallel_tool_calls: true

  openrouter:
    driver: openai_compatible
    api_key_env: OPENROUTER_API_KEY
    default_base_url: https://openrouter.ai/api/v1
    api_mode: chat_completions
    optional_for_runtime: true
    request:
      omit_usage_request: true
      omit_parallel_tool_calls_when_enabled: true
      headers:
        X-OpenRouter-Metadata: enabled
      extra_body:
        provider:
          allow_fallbacks: false
          require_parameters: true
      forbidden_fields: [models, fallbacks]
    telemetry:
      adapter: openrouter
```

Notes:
- Installed packages may export provider defaults first; this file is merged afterward and wins on key collisions.
- Override entries replace the full provider definition for the same provider key.
- Exactly one provider must set `default_for_runner: true`.
- `driver: openai_compatible` providers must define `base_url_env` or `default_base_url` and set `api_mode` explicitly.
- `optional_for_runtime: true` keeps a missing credential visible as degraded route readiness without preventing a valid default provider from starting.
- `request` defines immutable headers/body policy and fields that callers may not add. `omit_usage_request` suppresses deprecated provider usage-inclusion flags when accounting is automatic. Configured policy currently applies to `chat_completions` routes.
- `request.omit_parallel_tool_calls_when_enabled` omits an enabled parallel-tool hint on the wire, leaving tool-call batching to the selected model. OpenRouter uses this because strict parameter routing rejects the hint for endpoints such as Gemini. An explicit `false` is preserved: silently dropping a single-call restriction could change formatter behavior. Endpoints that cannot accept that restriction remain incompatible with those requests; the policy does not relax strict routing or add fallback providers.
- `supports.tool_search` (default `false`) declares OpenAI Responses hosted tool search. It is valid only with `api_mode: responses`; a model may set `supports_tool_search: true` only on such a provider (startup validation error otherwise).
- `telemetry.adapter` enables a content-free response decoder. The OpenRouter adapter records only selected route identifiers, routing attempt, latency, tokens, and authoritative billed cost.
- API key values are never stored in YAML, only env var names.

### models.yaml

Defines deployment override entries for the model catalog and maps each model to a provider key in `providers.yaml`.

```yaml
models:
  - model_id: gpt-6.1-sol
    name: GPT-6.1 Sol
    provider: openai
    default: true
    curator_visible: true

  - model_id: acme/model-x
    name: Model X
    provider: org_custom
    curator_visible: true
```

Notes:
- Installed packages may export model defaults first; this file is merged afterward and wins on `model_id` collisions.
- Override entries replace the full model definition for the same `model_id`.
- Unknown provider references are startup validation errors.
- `curator_visible: false` keeps internal or validator-only models (such as `gpt-6.1-terra`) hidden from Agent Workshop.
- `supports_tool_search: true` (default `false`) marks a model that can use hosted tool search; its provider must declare `supports.tool_search`.
- `replaces: [<model id>, ...]` lists older versions this entry replaces (ALL-1708). A saved agent,
  pinned revision or environment value that names a replaced id keeps that id and runs on this
  entry: its limits, reasoning levels and pricing apply, and every request, cost and trace record
  names this entry's id. A replaced id must not also be an entry, may be replaced by only one
  entry, and the list stays flat (the next version's entry lists every id it now replaces).
- `reasoning_map: {<level>: <level>}` maps a saved reasoning level this entry does not offer to one
  it offers. A saved level that is neither offered nor mapped is refused by name, never guessed.

#### Moving to a new model version

One catalog edit, made identically in `config/models.yaml` and
`packages/core/config/models.yaml`: give the current entry the new `model_id` and its facts, and
add the old id to its `replaces` list (keep the ids already there). Nothing saved is edited.
To roll back, make the old id the entry again and list the NEW id in its `replaces`, so agents
saved on the new id in between keep running. A plain revert of the edit is not a rollback: rows
saved on the new id would name an unknown model, and startup would refuse them.

### tool_loading.yaml

Declares how each runtime exposes its already-authorized tools to the model
(ALL-1280). Package exports (`kind: tool_loading`) load first; this file (or
`TOOL_LOADING_CONFIG_PATH`) replaces a runtime's whole policy.

```yaml
tool_loading_api_version: 1.0.0
runtimes:
  agent_studio:
    mode: deferred
    eager_tools: [search_studio_capabilities, read_studio_guide]
  validator:
    mode: eager
```

Notes:
- Runtimes: `agent_studio`, `chat_supervisor`, `flow_supervisor`, `extractor`, `validator`, `formatter`, `specialist`; every one needs a policy.
- Shipped defaults: `agent_studio` and `extractor` are deferred; every other runtime is eager. Extractors keep reading, staging, listing, evidence-recording, term-resolution and finalize tools visible and load `staged_object_corrections`, `evidence_maintenance`, `ontology_term_lookup` and `reference_data_lookup` on demand. A deferred agent's instructions gain a short "Tools loaded on demand" note naming each hidden group and its tools.
- Runtime classification: supervisors declare their runtime; other agents use their category (`Extraction` -> `extractor`, `Validation` -> `validator`, `Output` -> `formatter`, otherwise `specialist`). Custom agents follow their category.
- `mode: eager` sends every definition up front. `mode: deferred` defers namespaced function tools behind hosted tool search (only `deferred_namespaces` when listed); `eager_tools`, forced, required and `finalize_*` tools always stay eager.
- `on_unsupported_provider: eager` (default) runs a deferred policy eagerly on a provider/model without `supports_tool_search` and records mode `eager_provider_unsupported`; `fail` refuses the run.
- Namespaces come from package `tool_namespaces` exports (`id`, one description of at most 160 characters, `owner`); tools join one with `metadata.namespace` in their package `tools/bindings.yaml`. Startup fails on an unknown namespace, a `finalize_*`/builder-finalization tool in a namespace, or an agent with more than `TOOL_SURFACE_NAMESPACE_MAX_FUNCTIONS` tools in one namespace.
- An `agent.yaml` may declare a `tool_loading` block with the same fields for that agent only.

### tool_policy_defaults.yaml

Defines deployment override entries for default tool visibility and execution policies.

```yaml
tool_policies:
  search_document:
    display_name: Search Document
    description: Semantic search over the active document.
    category: Document
    curator_visible: true
    allow_attach: true
    allow_execute: true
    config: {}
```

Notes:
- Installed packages may export tool policy defaults first; this file is merged afterward and wins on `tool_key` collisions.
- Override entries replace the full tool policy definition for the same `tool_key`.
- Package runtime helpers can declare `config.system_managed_inheritance: true`
  with `curator_visible: false`, `allow_attach: false`, and `allow_execute: true`.
  This preserves tools from the authorized template or saved agent; it does not
  let curators attach unrelated hidden helpers. Current execution and group
  restrictions still apply. Defaults are database seeds, not startup overrides:
  forward backfills insert missing installed policies without changing existing
  operator decisions.
- Rows come only from migrations; nothing adds them at startup. A fresh database
  gets a row for every default because the table seed reads today's defaults,
  but an existing database does not. A new tool that an agent template lists or
  a package installs needs a migration that inserts its row from these
  defaults, as `a9b8c7d6e5f4` does for the topic-tag builder tools. Without the
  row, Agent Studio refuses to save a curator's copy of an agent that uses it.
  `backend/tests/integration/persistence/test_tool_policy_rows_after_upgrade.py`
  fails when such a row is missing after upgrading from production's rows.

### maintenance_message.txt

Optional plain-text banner content for maintenance mode.

Notes:
- The frontend banner and maintenance page read the first non-comment line from this file.
- Leave the file empty (or keep only comments) to disable the maintenance message.
- `scripts/maintenance_mode.sh` checks this file before enabling the maintenance page.

### agents/

This repo-local directory contains explicit source-development overrides. The
source Compose file mounts it at `/runtime/config/agents`, so its bundles win
over package defaults by intent. Public standalone installs load shipped agents
only from `runtime/packages/*/agents`; an operator may add overrides under
`runtime/config/agents/`.

Each agent bundle is a self-contained folder with:

- `agent.yaml` - Agent metadata, tools, and model configuration

Agent bundles may restrict availability to canonical IDs from `groups.yaml`:

```yaml
access:
  allowed_group_ids: [RGD]
```

The key is strict: unknown IDs, non-list values, duplicates, and non-canonical
case fail package loading. An omitted or empty list is unrestricted by group.
This contract persists and exposes provider-neutral availability metadata for
runtime and UI consumers. Runtime authorization and catalog filtering are not
enforced by this configuration layer.

Package agents may separately scope individual tools to authenticated groups:

```yaml
group_tool_policy:
  rules:
    - tool_id: zfin_genotype_context_helper
      allowed_group_ids: [ZFIN]
      field_paths:
        - expression_experiment.specimen_genomic_model
```

Each rule is both additive and restrictive. A ruled tool omitted from the base
`tools` list is added only for an allowed active group; a ruled tool already in
the base list is removed unless an allowed group is active. `field_paths` is
required so extractor-facing capabilities remain narrow and package-owned.
Unknown groups, duplicate tool rules, empty group lists, and empty field paths
fail package loading. Runtime exposure uses only authenticated `active_groups`,
never extracted provider values.

TraceReview reads only trace metadata `active_groups` for group context. IDs
remain opaque and are displayed verbatim (for example, `group-alpha`); reusable
TraceReview code does not supply organization-specific names or descriptions.
Alliance display metadata remains in `config/groups.yaml`. Missing, null, or
empty `active_groups` means no active group context. The obsolete `active_mods`
field is ignored, including when `active_groups` is empty (ALL-1084).

- `prompt.yaml` - The agent's system prompt
- `schema.py` - Pydantic output schema
- `group_rules/` - Optional group-specific behavior rules

See `config/agents/README.md` for the package-owned agent bundle contract.

## Environment Variables

Configuration files support environment variable substitution:

| Syntax | Behavior |
|--------|----------|
| `${VAR}` | Use value of VAR, error if not set |
| `${VAR:-default}` | Use value of VAR, or "default" if not set |

**Never commit actual secrets.** Use environment variables for:
- Database passwords
- API keys
- Authentication tokens

## Loading Order

At system startup:

1. `connections.yaml` is loaded to establish service connections.
2. `groups.yaml` is loaded for authentication mapping.
3. Package-backed provider/model/tool policy defaults load from
   `runtime/packages/*`.
4. The runtime override files in `runtime/config/` are merged on top.
5. The Agent Studio prompt is resolved from package exports and explicit
   `overrides.yaml` selection when more than one candidate is active.
6. Agent bundles are discovered from `runtime/packages/*/agents`.
7. Group rules are associated with agents based on `group_id` matching.
8. Domain packs are discovered from `runtime/packages/*/domain_packs` and used
   to interpret domain envelopes, automatic validation, review-row projections,
   and export/submission readiness.

## Override Behavior

- Providers, models, and tool policies merge in deterministic package order; the
  runtime files in `runtime/config/` win last on key collisions.
- Agent bundle names must be unique across loaded packages; duplicate names are
  startup errors.
- Tool binding collisions require an explicit selection in
  `runtime/config/overrides.yaml`.
- Multiple Agent Studio prompt exports require one explicit
  `agent_studio_prompt` selection in `runtime/config/overrides.yaml`. Any
  explicit selection must resolve to an active export, even when only one
  candidate is installed; there is no implicit substitution, filesystem
  fallback, or package-order winner.
- Domain-pack IDs must be unique and validated. Domain-pack metadata is the
  canonical home for object definitions, field paths, validator bindings, and
  required/export-blocking policy.

See [docs/deployment/modular-packages.md](../docs/deployment/modular-packages.md)
for the full runtime layout, package model, and upgrade workflow.

## Validation

The system validates configuration at startup:

- **Schema validation**: YAML structure matches expected format
- **Reference validation**: Tools referenced by agents exist
- **Domain-pack validation**: domain-pack schemas, fixtures, object/field
  references, and validator metadata are normalized before runtime use
- **Health checks**: External connections are reachable
- **Group validation**: Group rules reference valid group IDs

Errors are logged with specific file and line information for easy debugging.

## Org Onboarding: Add a Custom LLM Provider (No Code Changes)

1. Add provider config in `~/.agr_ai_curation/runtime/config/providers.yaml`.
2. Add model entries in `~/.agr_ai_curation/runtime/config/models.yaml` that reference that provider key.
3. Set required secrets/env vars (for example `ORG_CUSTOM_API_KEY`).
4. Restart backend.
5. Verify diagnostics:
   - `GET /api/admin/health/llm-providers`
   - Confirm no `errors` and provider readiness is `ready`.

If strict startup validation is too aggressive during local bring-up, set:

```bash
LLM_PROVIDER_STRICT_MODE=false
```

This downgrades missing API key checks to warnings (structural config errors still fail).
