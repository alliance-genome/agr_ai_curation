# Agent Development Guide

Comprehensive reference for the AGR AI Curation multi-agent architecture. Covers the full lifecycle from agent definition through runtime execution, including the unified database model, dynamic supervisor discovery, tool bindings, prompt management, and observability.

> **Last Updated:** February 2026 (Unified agents table, dynamic supervisor discovery, YAML + DB architecture)
>
> **Scope**: This guide is for repository contributors and core-package
> maintainers. Standard installs should extend agents, tools, and defaults
> through runtime packages in `~/.agr_ai_curation/runtime/packages/` and
> runtime config overrides in `~/.agr_ai_curation/runtime/config/`, not by
> editing repo `config/` or `backend/src/` directly. For the public runtime
> contract, see
> [Modular Packages and Upgrades](../../deployment/modular-packages.md).

---

## Table of Contents

1. [Quick Start: Environment & CLI](#quick-start-environment--cli)
2. [Architecture Overview](#architecture-overview)
3. [Critical Patterns (Read First)](#critical-patterns-read-first)
4. [Agent Lifecycle](#agent-lifecycle)
5. [Unified Agents Table](#unified-agents-table)
6. [YAML Configuration](#yaml-configuration)
7. [Tool System](#tool-system)
8. [Prompt Management](#prompt-management)
9. [Supervisor and Routing](#supervisor-and-routing)
10. [Multi-Provider Support](#multi-provider-support)
11. [Output Schemas](#output-schemas)
12. [Frontend Integration](#frontend-integration)
13. [Configuration & Environment Variables](#configuration--environment-variables)
14. [Testing & Validation](#testing--validation)
15. [Current Agents & Tools](#current-agents--tools)
16. [Troubleshooting](#troubleshooting)
17. [Resources](#resources)

---

## Quick Start: Environment & CLI

### Local stack & data access

- **Environment file** -- Run `make setup` once. This copies `.env.example` to `~/.agr_ai_curation/.env` (600 permissions), then repairs Langfuse-critical local values so secrets stay outside git and the local observability stack stays healthy.
- **Start everything** -- `make dev` (foreground) or `make dev-detached`. Services come up on:
  - Backend FastAPI: `http://localhost:8000`
  - Agent Studio (React): `http://localhost:3002/agent-studio` (set `DEV_MODE=true` in your env to bypass Cognito locally)
  - Langfuse: `http://localhost:3000`
  - Trace Review API (optional): `http://localhost:8001`
- **Data services** -- `docker compose` brings up Postgres (AI curation DB + prompt tables + unified agents table) on `localhost:5434`, Redis, Weaviate, ClickHouse, MinIO, and Langfuse worker. Use `docker compose logs -f backend` to watch agent telemetry.
- **Inspect agents** -- `docker compose exec postgres psql -U postgres ai_curation -c "SELECT agent_key, name, visibility, supervisor_enabled, is_active FROM agents ORDER BY agent_key;"`.
- **Inspect prompts** -- `docker compose exec postgres psql -U postgres ai_curation -c "SELECT agent_name, prompt_type, version, is_active FROM prompt_templates ORDER BY updated_at DESC LIMIT 20;"`.

---

## Architecture Overview

The system uses a **config-driven, database-backed** architecture where YAML files define the initial state and the database is the runtime authority.

### Key Components

1. **Package-backed YAML layer** (`runtime/packages/*/agents/<agent>/agent.yaml`, `prompt.yaml`, `group_rules/`) -- Source of truth for system agent definitions. Canonical repository sources live under `packages/core/agents/` and `packages/alliance/agents/`; `/runtime/config/agents` is the optional explicit override layer. `registry_builder.py` reads these bundles for UI metadata and Alembic migrations seed them into the database.

2. **Unified Agents Table** (`agents` in Postgres) -- Single table for both system agents (seeded from YAML) and custom agents (created via UI). Contains all runtime fields: instructions, model settings, tool IDs, output schema key, group rules config, supervisor routing, and visibility.

3. **Catalog Service** (`backend/src/lib/agent_studio/catalog_service.py`) -- Central runtime factory. `get_agent_by_id()` reads a row from the `agents` table and builds a live OpenAI Agents SDK `Agent` object with resolved tools, injected group rules, document context, and output schema.

4. **Registry Builder** (`backend/src/lib/agent_studio/registry_builder.py`) -- Builds `AGENT_REGISTRY` from YAML at import time. Provides metadata for the Agent Studio UI (categories, icons, documentation) without touching the database.

5. **Supervisor Agent** (`backend/src/lib/openai_agents/agents/supervisor_agent.py`) -- Dynamically discovers supervisor-enabled agents from the `agents` table and creates streaming tool wrappers. No hardcoded specialist imports.

6. **Agent Service** (`backend/src/lib/agent_studio/agent_service.py`) -- Database access layer for agent CRUD. Handles visibility rules (system/private/project), user scoping, and execution spec materialization.

7. **Config Loaders** (`backend/src/lib/config/`) -- Thread-safe loaders for agents, schemas, groups, connections, models, and providers. All support `force_reload` for cache invalidation.

8. **Package tool bindings** (`tools/bindings.yaml`, normalized into `TOOL_BINDINGS` in `catalog_service.py`) -- Declarative mapping from tool IDs to runtime resolver functions. Each binding declares its required execution context and callable import path.

### Data Flow

```text
runtime/packages/*/agents/*.yaml ──→ registry_builder.py ──→ AGENT_REGISTRY (UI metadata)
                                 └──→ Alembic migration ──→ agents table (runtime authority)
/runtime/config/agents/*.yaml (optional explicit override) ────────────────────────────────┘
                                                                  │
                                                                  ▼
                                                          get_agent_by_id()
                                                                  │
                                                  ┌───────────────┼───────────────┐
                                                  ▼               ▼               ▼
                                          resolve_tools()   build_runtime    resolve_output
                                          (package-backed   _instructions()   _schema()
                                           TOOL_BINDINGS)
                                                  │               │               │
                                                  ▼               ▼               ▼
                                      Agent(tools=..., instructions=..., output_type=...)
```

---

## Critical Patterns (Read First)

1. **Database is runtime authority** -- The `agents` table is what `get_agent_by_id()` reads at runtime. Package-owned YAML files are read during migrations and for UI metadata. Editing YAML alone will not change agent behavior until the database row is updated.

2. **No hardcoded agent files** -- Individual Python agent files (`gene_agent.py`, `disease_agent.py`, etc.) have been removed. All agents are built generically by `_create_db_agent()` in `catalog_service.py` from database rows.

3. **Dynamic supervisor discovery** -- The supervisor queries the `agents` table for `visibility='system'` + `supervisor_enabled=true` records and creates streaming tools dynamically. No imports or explicit wiring needed.

4. **Tool bindings are declarative** -- Packages export tools through `tools/bindings.yaml`; `catalog_service.py` normalizes those exports into `TOOL_BINDINGS`. The `resolve_tools()` function materializes tool instances at runtime.

5. **Prompt cache for group rules** -- Base prompts come from the `agents.instructions` column. Group rules come from the `prompt_templates` table via the prompt cache. `_inject_group_rules_with_overrides()` merges them at runtime.

6. **Envelope outputs with safe defaults** -- Output models (`*Envelope`) must allow empty responses: every field either `Optional[...] = None` or `Field(default_factory=list, ...)`. Missing defaults cause structured output failures.

7. **Structured-output enforcement** -- `inject_structured_output_instruction()` is called automatically by `_build_runtime_instructions()` when `output_schema_key` is set. This injects the "CRITICAL: ALWAYS PRODUCE ..." block.

8. **Context via closures, not params** -- API layers set `trace_id`, `session_id`, and `curator_id` using `src/lib/context`. Tools should capture context either when the tool is created or right before use. Do **not** add these as function parameters.

9. **Streaming tools for audit** -- Specialists are wrapped with `_create_streaming_tool()` so tool calls become audit events, batching nudges work, and prompts are logged only when the specialist actually runs.

---

## Agent Lifecycle

### System Agents (package-defined)

1. A package author creates `agents/my_agent/agent.yaml`, `prompt.yaml`, and optional `group_rules/` inside a runtime package.
2. If shipped packages are being maintained from this repository, use `packages/core/agents/<agent>/` for generic shipped agents, `packages/alliance/agents/my_agent/` for shipped Alliance specialists, and `config/agents/` only for explicit source-development overrides.
3. An Alembic migration reads the package-backed YAML and inserts a row into `agents` with `visibility='system'`.
4. At backend startup, `registry_builder.py` reads the bundle to build `AGENT_REGISTRY` for UI metadata.
5. The prompt cache loads active prompts from `prompt_templates` for group rule injection.
6. When the supervisor is created, it queries the `agents` table and builds streaming tools for each enabled agent.
7. When a user query matches the agent's routing description, the supervisor calls the streaming tool.
8. `get_agent_by_id()` builds a fresh `Agent` instance from the DB row with resolved tools, injected group rules, and output schema.

### Custom Agents (UI-created)

1. Curator creates an agent via the Agent Studio UI
2. A row is inserted into `agents` with `visibility='private'` and `supervisor_enabled=false`
3. The agent is immediately available for flow execution and direct invocation
4. No YAML files, no migrations, no code changes required

---

## Unified Agents Table

The `agents` table (`backend/src/models/sql/agent.py`) stores all agent records:

### Key Columns

| Column | Type | Purpose |
|--------|------|---------|
| `agent_key` | String(100) | Unique identifier, used as lookup key |
| `name` | String(255) | Display name |
| `instructions` | Text | Full prompt text |
| `model_id` | String(100) | Registered LLM model identifier (e.g., `gpt-6.1-sol`) |
| `model_temperature` | Float | Temperature setting |
| `model_reasoning` | String(20) | Reasoning effort level |
| `tool_ids` | JSONB | List of tool IDs (e.g., `["agr_curation_query"]`) |
| `output_schema_key` | String(100) | Pydantic class name resolved from the agent bundle schema module |
| `group_rules_enabled` | Boolean | Whether to inject group-specific rules |
| `group_rules_component` | String(100) | Prompt cache key for group rule lookup |
| `group_prompt_overrides` | JSONB | Per-group prompt overrides (custom agents) |
| `visibility` | String(20) | `system`, `private`, or `project` |
| `user_id` | Integer | Owner (NULL for system agents) |
| `project_id` | UUID | Project scope (for `project` visibility) |
| `supervisor_enabled` | Boolean | Whether the supervisor can route to this agent |
| `supervisor_description` | Text | Routing hint for the supervisor |
| `supervisor_batchable` | Boolean | Whether batching nudges apply |
| `show_in_palette` | Boolean | Whether to show in Flow Builder palette |
| `is_active` | Boolean | Soft delete flag |

### Visibility Rules

- **system**: Visible to all users. Created from package-backed YAML via migration.
- **private**: Visible only to the owner (`user_id`). Created via Agent Studio.
- **project**: Visible to all members of the associated project. Created via Agent Studio.

---

## YAML Configuration

### agent.yaml Reference

Use `<agent_root>` below to mean either:

- `~/.agr_ai_curation/runtime/packages/<package>/agents/<agent>/` for a standalone install, or
- `packages/core/agents/<agent>/` when maintaining a generic shipped `agr.core` agent, `packages/alliance/agents/<agent>/` for shipped `agr.alliance` specialists, or `/runtime/config/agents/<agent>/` for an explicit deployment override.

See the runtime bundle contract in `config/agents/README.md` or the repository
template at `config/agents/_examples/basic_agent/agent.yaml` for all fields. Key sections:

- **Basic info**: `agent_id`, `name`, `description`, `category`, `subcategory`
- **Supervisor routing**: `supervisor_routing.enabled`, `.description`, `.batchable`, `.batching_entity`
- **Tools**: List of tool IDs that map to the merged package-backed runtime tool registry
- **Output schema**: Class name from `<agent_root>/schema.py`
- **Model config**: `model`, `temperature`, `reasoning` (supports `${ENV_VAR:-default}` syntax)
- **Frontend**: `icon`, `show_in_palette`
- **Group rules**: `group_rules_enabled`

### prompt.yaml Reference

```yaml
agent_id: my_agent
content: |
  [Full prompt text with markdown formatting]
```

The prompt content is seeded into the `prompt_templates` table by the Alembic migration. At runtime, the prompt is stored directly in the `agents.instructions` column. Group rules are fetched from the prompt cache and injected dynamically.

### Group Rules

Group rules are YAML files under `<agent_root>/group_rules/`. Each file has:

```yaml
group_id: FB          # Must match the active groups config key
content: |
  [Organization-specific instructions]
```

These are seeded into `prompt_templates` with `prompt_type='group_rules'` and injected into the agent's instructions at runtime when the user belongs to that group.

---

## Tool System

### Available Tools

Public and organization-specific tools are implemented inside runtime packages.
Each package exports its tool IDs through `tools/bindings.yaml`, and the
backend merges those exports into the runtime tool registry exposed through
`TOOL_BINDINGS` in `catalog_service.py`. In this repository, the shipped
Alliance tool catalog lives under
`packages/alliance/python/src/agr_ai_curation_alliance/tools/`, while `agr.core`
is the minimal generic-agent/startup package.

| Tool ID | Category | Description |
|---------|----------|-------------|
| `agr_curation_query` | Database | Multi-method AGR curation DB access (genes, alleles, anatomy, life stages, GO terms) |
| `curation_db_sql` | Database | Parameterized SQL against curation DB (disease ontology) |
| `search_document` | PDF | Weaviate hybrid search over uploaded PDFs |
| `read_section` | PDF | Read full text of a document section |
| `read_subsection` | PDF | Read full text of a subsection |
| `alliance_api_call` | API | Alliance REST API (orthology) |
| `chebi_api_call` | API | ChEBI chemical database API |
| `quickgo_api_call` | API | QuickGO Gene Ontology API |
| `go_api_call` | API | GO Consortium annotations API |
| `explain_formatter_capabilities` | Output | Describe source-backed formatter projection capabilities |
| `inspect_output_artifacts` | Output | Inspect saved extraction/result artifacts available for export |
| `inspect_output_rows` | Output | Inspect bounded saved rows from a formatter bundle |
| `inspect_field_values` | Output | Inspect distinct saved values for a bundle field |
| `build_default_projection_plan` | Output | Build a source-backed default CSV/TSV/JSON projection plan |
| `validate_output_projection` | Output | Validate a formatter projection plan without saving |
| `preview_output_projection` | Output | Preview a validated formatter projection plan without saving |
| `finalize_and_save` | Output | Save a validated source-backed projection as CSV/TSV/JSON |
| `formatter_cannot_complete` | Output | Report an unsupported export request without fabricating rows |

The formatter tools are runtime-bound and require a saved extraction-result
bundle plus output format context. They are not ordinary package-callable tools.
Removed raw file writers such as `save_csv_file(data_json=...)` are hidden from
curator attachment and rejected by catalog resolution; formatter agents must not
receive model-authored row arrays or file bytes.

For guided file exports, the formatter maps identifiers the curator explicitly
asks to retain to saved catalog fields and passes their refs to
`finalize_and_save` in `requested_identifier_refs`. An empty list means the
request has no such fields. A direct column, a split or joined list, or a grouped
JSON key can carry an identifier. Finalization checks included rows after cell
overrides and reports any identifier that the layout drops or replaces.
A required identifier without a source field goes through
`formatter_cannot_complete`. Direct export uses its fixed field selection.

On successful `finalize_and_save`, specialist streaming returns a deterministic
`{status: "ok", saved_file: true, file: {...}}` handoff to the supervisor using
the same safe FileInfo fields as `FILE_READY`. Metadata is invocation-local.
Duplicate saves retain the original file and do not emit another download card.
Failed saves or `formatter_cannot_complete` do not establish this success
contract. A save that reports success but omits required file metadata returns
`handoff_error` with `saved_file: true` and missing field names, without
inventing a link or claiming the save failed. Existing file authorization and
storage contracts are unchanged.

Formatter runs end at a successful finalize. Agents with the formatter tools
(packaged CSV, TSV, JSON and chat output formatters, and custom agents built
from them) stop as soon as `finalize_and_save` or `finalize_chat_output` returns
`status: ok`: the model writes no closing text, and that receipt becomes the
run's output. Any other result goes back to the model. After an invalid or
failed finalize it can repair the plan, retry, or call
`formatter_cannot_complete`. After `formatter_cannot_complete` the model still
writes its closing text, and each caller returns what it returned before: a flow
file output step and an ad hoc chat export return that closing text to the
supervisor, and a flow chat output step returns the recorded cannot-complete
payload. A flow's curator-facing failure reason comes from the cannot-complete
payload in both flow cases.

### Tool Bindings

Each package binding declaration in `tools/bindings.yaml` declares:

- **`binding_kind`**: `static` (no context needed) or `context_factory` (needs runtime context)
- **`required_context`**: List of execution context fields needed (e.g., `["document_id", "user_id"]`)
- **`callable` / `callable_factory`**: Python import path used to build the tool instance

```yaml
package_id: agr.alliance
bindings_api_version: 1.0.0
tools:
  - tool_id: agr_curation_query
    binding_kind: static
    callable: agr_ai_curation_alliance.tools.agr_curation:agr_curation_query
    required_context: []
  - tool_id: search_document
    binding_kind: context_factory
    callable_factory: agr_ai_curation_alliance.tools.documents:create_search_document_tool
    required_context: [document_id, user_id]
```

At runtime, `catalog_service.py` materializes the merged package exports into
`TOOL_BINDINGS` and `TOOL_REGISTRY` for resolution and UI metadata.

### Adding a New Tool Binding

When adding a new tool that agents reference:

1. For a standalone install or custom org package, create the tool module inside the package's `python/src/.../tools/` tree and declare it in that package's `tools/bindings.yaml`.
2. For shipped-package maintenance, update `packages/alliance/python/src/agr_ai_curation_alliance/tools/` and `packages/alliance/tools/bindings.yaml`, keeping the repo mirror docs aligned.
3. Only edit `catalog_service.py` or the package runtime modules when the runtime needs new binding semantics, validation, or resolver behavior.
4. If the tool wraps an upstream client or shared dependency, complete the
   dependency-backed activation gate in [ADDING_NEW_TOOL.md](./ADDING_NEW_TOOL.md)
   before granting agents access or marking dependent validators active.
5. See [ADDING_NEW_TOOL.md](./ADDING_NEW_TOOL.md) for the package-authoring walkthrough.

### Tool Resolution at Runtime

When `get_agent_by_id()` builds an agent, it calls `resolve_tools()` which:

1. Reads the `tool_ids` JSONB array from the agent's DB row
2. Canonicalizes method-level aliases back to parent tool IDs
3. Looks up each tool in the merged `TOOL_BINDINGS` built from package exports
4. Validates that required execution context is present
5. Calls the resolver function to get the tool instance

---

## Prompt Management

### Prompt Sources

- **System agent instructions**: Stored in `agents.instructions` column, seeded from package-owned `prompt.yaml` during migration
- **Group rules**: Stored in `prompt_templates` table with `prompt_type='group_rules'`, accessed via the prompt cache
- **Custom agent instructions**: Written directly to `agents.instructions` by the Agent Studio UI

### Prompt Cache

The prompt cache (`backend/src/lib/prompts/cache.py`) loads active prompts from `prompt_templates` at startup. Group rules are fetched from this cache during agent construction.

```bash
# Refresh cache after editing prompts
curl -X POST http://localhost:8000/api/admin/prompts/cache/refresh
```

### Editing Prompts

**For system agents** -- Update via the Admin API:

```bash
curl -X POST http://localhost:8000/api/admin/prompts \
  -H 'Content-Type: application/json' \
  -d '{
    "agent_name": "gene",
    "prompt_type": "system",
    "content": "Updated prompt text...",
    "change_notes": "Improved search strategy",
    "activate": true
  }'

# Refresh cache
curl -X POST http://localhost:8000/api/admin/prompts/cache/refresh
```

**For custom agents** -- Edit through the Agent Studio UI, which updates `agents.instructions` directly.

### Prompt Execution Logging

When a specialist agent runs, `commit_pending_prompts()` records which prompt versions were used in `prompt_execution_log`. This provides an audit trail for prompt changes.

---

## Supervisor and Routing

### Dynamic Agent Discovery

The supervisor no longer hardcodes specialist imports. Instead, `_create_dynamic_specialist_tools()` in `supervisor_agent.py`:

1. Queries `agents` table: `visibility='system'` AND `supervisor_enabled=true` AND `is_active=true`
2. For each row, calls `get_agent_by_id()` to build a runtime `Agent` instance
3. Wraps each agent with `_create_streaming_tool()` for audit visibility
4. Document-dependent agents are skipped if no document is loaded

### Routing Table

The supervisor's routing instructions include a dynamically generated markdown table from `generate_routing_table()`:

```
| Tool | When to Use |
|------|-------------|
| ask_gene_specialist | Use for validating genes against the database... |
| ask_allele_specialist | Use for validating allele/variant identifiers... |
```

This table is built from `supervisor_description` fields in the `agents` table.

### Batching

For specialists with batching metadata in the agent registry, the runtime reminds
the supervisor about batching when consecutive calls to the same tool reach
`BATCHING_NUDGE_THRESHOLD` (default 3). Setting it to 1 triggers a reminder on
the first call.

Ordered flows omit this reminder from typed validator receipts. The status
header is followed by a single JSON object so the executor can add
`saved_artifact_input_coverage` for truncated or withheld inputs and TraceReview
can parse the receipt.

---

## Multi-Provider Support

### Model Catalog

Models are defined in `config/models.yaml` and loaded by `backend/src/lib/config/models_loader.py`. The catalog provides:

- Model selection UI for curators (via Agent Studio)
- Capability metadata (reasoning support, temperature support)
- Provider routing (OpenAI, Groq, etc.)

### Provider Configuration

Providers are defined in `config/providers.yaml` and loaded by `backend/src/lib/config/providers_loader.py`. Each provider declares:

- API endpoint and authentication
- Capability flags (parallel tool calls, reasoning support)
- Model-to-provider mapping

Provider routing is catalog-driven. Exactly one provider across
`config/providers.yaml` and installed package provider drop-ins must set
`default_for_runner: true`; there is no environment switch for changing the
default provider. Environment variables still supply provider credentials and
may override per-agent model selection.

### Per-Agent Model Override

Set environment variables to override an agent's default model:

```bash
AGENT_GENE_MODEL=gpt-6.1-sol
AGENT_SUPERVISOR_MODEL=gpt-6.1-sol
AGENT_PDF_MODEL=gpt-6.1-sol
```

---

## Output Schemas

For package-authored agents, output schemas live in the bundle's `schema.py`.
The shipped `agr.alliance` package keeps its schema modules in repo-controlled source,
and `output_schema_key` maps to the exported class name that runtime schema
discovery resolves.

### Rules

- Every field has a `description` (feeds structured output instructions)
- Never use `Field(...)` in envelopes; defaults are mandatory
- Keep names snake_case; prefer flat structures
- The catalog service calls `_resolve_output_schema()` to look up the class by name

### Current core schemas

| Schema | Used By |
|--------|---------|
| `GeneValidationEnvelope` | Gene agent |
| `AlleleValidationEnvelope` | Allele agent |
| `DiseaseResultEnvelope` | Disease agent |
| `ChemicalResultEnvelope` | Chemical agent |
| `GeneOntologyResultEnvelope` | Gene ontology agent |
| `GOAnnotationResultEnvelope` | GO annotations agent |
| `OrthologResultEnvelope` | Orthologs agent |
| `OntologyTermValidationResult` | Ontology term resolver agent |

---

## Frontend Integration

No hardcoded icon maps or agent lists. Agent Studio fetches metadata dynamically:

- `GET /api/agent-studio/registry/metadata` -- Returns `AGENT_REGISTRY` data (built from YAML)
- `GET /api/agent-studio/catalog` -- Returns prompt catalog with version info
- Agent creation/editing via `POST /api/agent-studio/agents`

The Flow Builder palette, trace badges, and Tool Inspector all derive from registry metadata.

---

## Configuration & Environment Variables

### Per-Agent Overrides

```bash
AGENT_MY_AGENT_MODEL=gpt-6.1-sol
AGENT_MY_AGENT_REASONING=low
AGENT_MY_AGENT_TEMPERATURE=0.2
```

### Global Settings

```bash
OPENAI_API_KEY=sk-...
AGENT_SUPERVISOR_MODEL=gpt-5.6-sol
AGENT_MAX_TURNS=20
```

### Database Connections

```bash
CURATION_DB_URL=postgresql://user:pass@host:port/db
DATABASE_URL=postgresql://user:pass@host:port/ai_curation
```

### Docker Compose

Environment variables are passed through for every `AGENT_*` value, so you usually don't need to edit `docker-compose.yml` unless the agent needs a brand-new service or secret.

---

## Testing & Validation

### Static Checks

```bash
# Validate YAML syntax for a package-owned agent bundle
python3 -c "import yaml; yaml.safe_load(open('<agent_root>/agent.yaml'))"

# Run unit tests
docker compose -f docker-compose.test.yml run --rm backend-unit-tests \
  python -m pytest tests/unit/ -v
```

### Runtime Checks

```bash
# Rebuild backend
docker compose up -d backend --build

# Refresh prompt cache
curl -X POST http://localhost:8000/api/admin/prompts/cache/refresh

# Chat via Agent Studio and confirm routing
docker compose logs backend | grep my_agent

# Inspect Langfuse for traces
# http://localhost:3000
```

### Database Inspection

```bash
# Check agent exists and is active
docker compose exec postgres psql -U postgres ai_curation -c \
  "SELECT agent_key, name, supervisor_enabled, is_active FROM agents WHERE agent_key = 'my_agent';"

# Check prompts
docker compose exec postgres psql -U postgres ai_curation -c \
  "SELECT agent_name, prompt_type, version, is_active FROM prompt_templates WHERE agent_name = 'my_agent';"
```

---

## Current Agents & Tools

### System Agents

| Agent Key | Category | Description |
|-----------|----------|-------------|
| `supervisor` | Routing | Routes chat queries to specialist tools |
| `pdf` | Extraction | Document extraction with hybrid search |
| `gene_expression` | Extraction | Gene expression annotation from PDFs |
| `gene` | Validation | Gene symbol/ID validation against AGR |
| `allele` | Validation | Allele/variant validation against AGR |
| `disease` | Validation | Disease Ontology (DOID) mapping |
| `chemical` | Validation | ChEBI chemical compound lookup |
| `gene_ontology` | Validation | GO term lookup via QuickGO |
| `go_annotations` | Validation | GO annotations via GO Consortium API |
| `orthologs` | Validation | Cross-species ortholog lookup |
| `ontology_term_validation` | Validation | Typed ontology term resolver |
| `chat_output` | Output | Final answer formatting |
| `csv_formatter` | Output | CSV file output |
| `tsv_formatter` | Output | TSV file output |
| `json_formatter` | Output | JSON file output |

When these output agents are used as terminal flow steps, they define the
requested presentation of completed artifacts. The flow executor owns the
projection, filtering, sorting, grouping, serialization, file save, and chat
rendering.

### Tools

See `packages/alliance/tools/bindings.yaml` and the normalized `TOOL_REGISTRY` /
`TOOL_BINDINGS` in `catalog_service.py` for the complete list. Key tools:

- `agr_curation_query` -- Multi-method AGR database access
- `search_document`, `read_section`, `read_subsection` -- Weaviate PDF search
- `curation_db_sql` -- Direct SQL for disease ontology
- REST API wrappers: `alliance_api_call`, `chebi_api_call`, `quickgo_api_call`, `go_api_call`
- File output: runtime-bound formatter projection tools such as
  `build_default_projection_plan`, `validate_output_projection`,
  `preview_output_projection`, `finalize_and_save`, and
  `formatter_cannot_complete`

---

## Troubleshooting

| Symptom | Checks |
|---------|--------|
| Agent not in supervisor | `supervisor_enabled=true` in DB? `is_active=true`? `visibility='system'`? |
| Agent not in Flow Builder palette | `show_in_palette=true` in DB? Agent in `AGENT_REGISTRY`? |
| "Unknown agent_id" error | Agent row missing from `agents` table. Run migration or insert manually. |
| "Unknown tool binding" error | Tool not exported correctly from a package `tools/bindings.yaml`, or the merged runtime registry rejected the binding. |
| Schema not found | `output_schema_key` doesn't match a class in the installed or package-owned agent bundle `schema.py`. Check exact spelling. |
| Prompt changes not reflected | Refresh cache: `curl -X POST http://localhost:8000/api/admin/prompts/cache/refresh`. For `agents.instructions`, restart backend. |
| Group rules not injected | `group_rules_enabled=true`? `group_rules_component` set? Active group rule prompt in `prompt_templates`? |
| Tool errors at runtime | Check `TOOL_BINDINGS.required_context` -- missing `document_id` or `database_url`? |
| Supervisor routing failures | Improve `supervisor_description` in DB. Check logs: `docker compose logs backend \| grep ask_my_agent` |
| Langfuse missing traces | Verify Langfuse credentials in `.env`. Check `LANGFUSE_HOST`, `LANGFUSE_SECRET_KEY`. |

---

## Resources

- `README.md` (repo root) -- Platform overview and entry points
- `Makefile` -- `dev`, `dev-build`, `rebuild-backend`, `trace-review`, `test-*` commands
- `docs/developer/README.md` -- Map of available developer docs
- `scripts/README.md` -- Utility scripts documentation
- `backend/src/lib/agent_studio/catalog_service.py` -- Central agent factory and tool resolution
- `backend/src/lib/agent_studio/registry_builder.py` -- YAML-to-registry conversion
- `backend/src/lib/agent_studio/agent_service.py` -- Database agent CRUD
- `backend/src/models/sql/agent.py` -- Unified agent SQL model
- `backend/src/lib/openai_agents/agents/supervisor_agent.py` -- Dynamic supervisor with tool discovery
- `backend/src/lib/config/` -- All configuration loaders
- `packages/core/` -- Shipped `agr.core` (Alliance Core) package source, manifests, defaults, and generic runtime-agent bundles
- `packages/alliance/` -- Shipped `agr.alliance` (Alliance Defaults) specialist/tool package source
- `config/models.yaml` -- Model catalog
- `config/agents/` -- Explicit source-development runtime overrides and authoring examples
- Langfuse docs: https://langfuse.com/docs
- OpenAI Agents SDK: https://github.com/openai/openai-agents-python


### Awaited document preparation

Chat, flow execution, and direct benchmark execution await `DocumentContext.fetch`
before constructing document-aware agents. Synchronous flow builders require a
prepared `doc_context` when given a document ID; they perform no metadata retrieval.
Supplied context and warm tenant-scoped cache entries avoid additional retrieval.

`DOCUMENT_CONTEXT_STAGE_TIMEOUT_SECONDS` (default 10 seconds) bounds the hierarchy
fetch. A failed or timed-out fetch leaves the agent without a section list; it does
not fail the run. Agents are not given the paper's abstract; they read the Abstract
section with the reading tools like any other section. This replaces
the old executor `future.result(timeout=10)` wait, whose executor shutdown could
block beyond that value. The new timeout stops awaiting work; it does not kill
synchronous database/client operations already running in a worker. Cancellation
propagates without starting another strategy or publishing a cache entry. Workers
finish and close their own Weaviate/SQL sessions; provider cleanup may take time.
Thread-dispatch failure is an optional-context failure, never a reason to execute
blocking retrieval on the event loop. Cold connection setup also runs in workers,
with singleton initialization serialized until the connection is ready.

`DOCUMENT_CONTEXT_CACHE_TTL_SECONDS` retains the 600-second default, including
negative (all-None) and partial results. Invalidating a document revokes its active
cache fills, so obsolete completions cannot repopulate the entry. Concurrent cold
misses remain independent (including same-key misses): each run owns its actual
requests and costs; the last non-invalidated completed fill wins. No tasks or costs
are shared across runs or event loops. Active fill bookkeeping is released on
completion or cancellation, without retaining invalidation tombstones.

Preparation stays inside flow preparation cost scopes and before direct benchmark
invocation capture/stage scopes. Awaiting and `asyncio.to_thread` preserve contextvars;
actual LLM requests retain measured request and child-invocation accounting. Tests
use event barriers to demonstrate loop responsiveness; this is synthetic/code
validation, not a measured production latency or throughput improvement.
