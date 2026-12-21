# AI Curation Platform – HTTP + CLI Reference

_Primary goal: give engineers (or LLM agents) everything required to exercise the production-grade API surface end-to-end, including authentication, streaming semantics, document ingestion, and feedback loops._

## Table of Contents
1. [Deploy & Quick Start](#deploy--quick-start)
2. [Base URLs & Auth Modes](#base-urls--auth-modes)
3. [Endpoint Summary](#endpoint-summary)
4. [Chat & Conversation API (`/api/chat`)](#chat--conversation-api-apichat)
5. [Document Lifecycle API (`/weaviate/documents`)](#document-lifecycle-api-weaviatedocuments)
6. [Chunk & Search API (`/weaviate/documents/{id}/chunks`)](#chunk--search-api)
7. [Processing Controls (`/weaviate/documents/{id}/reembed`)](#processing-controls)
8. [Settings and Schema (`/weaviate`)](#settings-and-schema)
9. [Health & Monitoring (`/weaviate/health|readiness`)](#health--monitoring)
10. [Feedback API (`/api/feedback`)](#feedback-api)
11. [User & Auth Utilities (`/api/auth`, `/api/users`)](#user--auth-utilities)
12. [PDF Viewer Metadata API (`/api/pdf-viewer`)](#pdf-viewer-metadata-api)
13. [Trace Review Claude API (`/api/claude/traces`)](#trace-review-claude-api)
14. [Workflow Analysis API (`/api/workflow-analysis`)](#workflow-analysis-api)
15. [Ontology CLI (no HTTP endpoints yet)](#ontology-cli)
16. [Streaming Event Reference](#streaming-event-reference)
17. [End-to-End Workflows](#end-to-end-workflows)
18. [Status & Error Reference](#status--error-reference)
19. [Appendix & Resources](#appendix--resources)
20. [Project-shared curation flows](#project-shared-curation-flows)

---

## Deploy & Quick Start

```bash
# 1. Copy .env.example → .env and set DEV_MODE=true for local auth bypass
cp .env.example .env
sed -i 's/DEV_MODE=.*/DEV_MODE=true/' .env

# 2. Launch backend stack
docker compose up backend weaviate postgres -d

# 3. Confirm backend is serving
curl http://localhost:8000/weaviate/health
```

- **Default base URL**: `http://localhost:8000`
- **PDF bytes**: served only through the authenticated, ownership-checked
  `/api/pdf-viewer/documents/<document-id>/content` endpoint.
- **PDF extraction service**: reachable at `https://pdfx.alliancegenome.org` (VPN/network policy permitting)

> All cURL snippets assume DEV mode (auth bypass). For Cognito-protected deployments see [Base URLs & Auth Modes](#base-urls--auth-modes).

### Minimal local sanity test (DEV mode)
These steps exercise upload → load → short-token search (uses lexical-first retrieval).

```bash
# 0) Make sure backend is healthy
docker compose ps              # backend should be healthy
curl http://localhost:8000/weaviate/health

# 1) Upload a PDF (multipart)
curl -X POST http://localhost:8000/weaviate/documents/upload \
  -F file=@sample_fly_publication.pdf
# If duplicate: response includes existing_document_id and existing_filename to locate and reuse.

# 2) Check status (optional)
DOC=1379822b-95c7-4dae-b67b-cd30532b598b   # replace with your doc_id
curl http://localhost:8000/weaviate/documents/$DOC/status | jq

# 3) Load the document into chat context
curl -X POST http://localhost:8000/api/chat/document/load \
  -H 'Content-Type: application/json' \
  -d "{\"document_id\": \"$DOC\"}" | jq

# 4) Ask a short-token query (lexical-first path)
curl -X POST http://localhost:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message": "Does the loaded paper mention Rh1? Cite page.", "session_id": null}'
```

If the paper contains the short token (e.g., “Rh1”), the reply should now cite the page/quote; short/symbol-like queries use a lexical-first strategy to reduce false “not found.”

---

## Base URLs & Auth Modes

### Prefix map

| Prefix | Domain | Examples |
|--------|--------|----------|
| `/api/chat` | Hierarchical CrewAI chat + document routing | `/api/chat/stream`, `/api/chat/document/load` |
| `/api/users` | Authenticated user profile | `/api/users/me` |
| `/api/auth` | Cognito login/logout/callback | `/api/auth/login` |
| `/api/feedback` | Curator feedback capture | `/api/feedback/submit` |
| `/api/pdf-viewer` | Viewer metadata + signed URLs | `/api/pdf-viewer/documents` |
| `/weaviate/*` | All document/chunk/schema/processing controls | `/weaviate/documents`, `/weaviate/settings` |

### Authentication modes

| Mode | When to use | How |
|------|-------------|-----|
| **DEV mode** | Local testing / CI. Skips Cognito and injects a mock user (`sub=dev-user-123`). | Ensure `DEV_MODE=true` before starting backend. No cookies or headers required. |
| **API Key** | Programmatic access, CI/CD, monitoring, LLM agents. Works in production without Okta login. | Pass `X-API-Key` header with the value from `TESTING_API_KEY` env var. |
| **Okta (prod)** | Interactive browser sessions. Required for tenant scoping & feedback attribution. | 1) Visit `/api/auth/login` (redirects to Okta). 2) After login, callback sets the session cookie. 3) Reuse that cookie for all API calls. |

#### API Key Authentication (Recommended for programmatic access)

The API key bypasses Okta authentication and is ideal for:
- Automated testing and CI/CD pipelines
- Monitoring and health checks
- LLM agents and programmatic integrations
- Command-line testing against production

**Configuration** (in `.env`):
```bash
# Required: The API key value
TESTING_API_KEY=your-secret-api-key-here

# Optional: Customize the authenticated user identity
TESTING_API_KEY_USER=api-user-id        # Default: "test-user"
TESTING_API_KEY_EMAIL=api@example.com   # Default: "test@localhost"
TESTING_API_KEY_GROUPS=developers       # Default: "developers"
TESTING_API_KEY_MODS=MGI,WB             # Default: "" (empty = all MODs)
```

**Usage**:
```bash
# Pass the X-API-Key header with all requests
API_KEY="your-secret-api-key-here"

# Create a chat session
curl -X POST "https://ai-curation.alliancegenome.org/api/chat/session" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $API_KEY"

# Send a chat message
curl -X POST "https://ai-curation.alliancegenome.org/api/chat" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $API_KEY" \
  -d '{
    "message": "What genes are associated with Parkinson disease?",
    "session_id": "your-session-id",
    "user_id": "api-user",
    "conversation_history": []
  }'

# List documents
curl -s "https://ai-curation.alliancegenome.org/api/weaviate/documents" \
  -H "X-API-Key: $API_KEY"

# Check user identity
curl -s "https://ai-curation.alliancegenome.org/api/users/me" \
  -H "X-API-Key: $API_KEY"
```

#### Checking auth state
```bash
# DEV mode (no cookie needed)
curl http://localhost:8000/api/users/me | jq

# API Key (production)
curl -H "X-API-Key: $API_KEY" https://ai-curation.alliancegenome.org/api/users/me | jq

# Okta (capture cookies)
curl -L -c cookies.txt "http://localhost:8000/api/auth/login"   # follow UI login manually
curl -b cookies.txt http://localhost:8000/api/users/me | jq
```

If Okta isn't configured and `DEV_MODE=false`, protected endpoints return `401` unless a valid `X-API-Key` header is provided.

---

## Endpoint Summary

| Domain | Method(s) | Path | Notes |
|--------|-----------|------|-------|
| Chat | POST | `/api/chat`, `/api/chat/stream` | JSON payload `{ "message": str, "session_id": optional }`. Streaming uses Server-Sent Events. |
| Chat context | POST/GET/DELETE | `/api/chat/document/load`, `/api/chat/document` | Manage the active PDF for the current user. |
| Sessions | POST/GET/PATCH/DELETE | `/api/chat/session*`, `/api/chat/history*`, `/api/chat/conversation*` | Create durable sessions, browse/search history, fetch detail, rename/delete sessions, reset memory. |
| Documents | GET/POST/DELETE | `/weaviate/documents*` | Upload PDFs (multipart), list, inspect, delete, download artifacts. |
| Processing | POST/GET | `/weaviate/documents/{id}/status`, `/progress/stream`, `/reembed` | Track pipeline or trigger re-embedding. |
| Chunks | GET | `/weaviate/documents/{id}/chunks` | Paginated chunk + provenance retrieval. |
| Config | GET/PUT | `/weaviate/settings`, `/weaviate/schema` | Inspect/update embeddings & schema. |
| Health | GET | `/weaviate/health`, `/weaviate/readiness`, `/weaviate/documents/pdf-extraction-health` | Service readiness + PDF extraction connectivity. |
| Feedback | POST | `/api/feedback/submit` | Two-phase handler (fast ack + background Langfuse enrichment). |
| Users/Auth | GET/POST | `/api/users/me`, `/api/auth/login|logout|callback` | Identity & tokens. |
| PDF viewer | GET | `/api/pdf-viewer/documents*` | Metadata + signed viewer URLs (no auth in current build). |
| Trace Review compatibility API | GET | `/api/claude/traces/{id}/*` | Token-aware trace analysis through the stable internal route (runs on port 8001). |
| Workflow Analysis | POST | `/api/workflow-analysis/stream` | Streaming trace analysis with SSE. |
| CLI | python module | `backend/cli/ontology.py` | Only supported path for ontology loading/inspection today. |

The sections below detail each group with payloads and SSE formats.

---

## Chat & Conversation API (`/api/chat`)

All routes require a valid user (DEV mock or Cognito cookie).

### 1. Create session
```bash
curl -X POST http://localhost:8000/api/chat/session | jq
```
Response (`SessionResponse`):
```json
{
  "session_id": "1d6210d4-7af1-4bff-b797-0f3e54d99025",
  "created_at": "2025-01-24T14:22:03.918794+00:00",
  "updated_at": "2025-01-24T14:22:03.918794+00:00",
  "title": null,
  "active_document_id": null,
  "active_document": null
}
```
Use the returned `session_id` in subsequent chat calls; omit it to auto-generate one per request.

### 2. Manage active document context
```bash
# Load
curl -X POST http://localhost:8000/api/chat/document/load \
  -H 'Content-Type: application/json' \
  -d '{"document_id": "<doc-uuid>"}' | jq

# Inspect
curl http://localhost:8000/api/chat/document | jq

# Clear
curl -X DELETE http://localhost:8000/api/chat/document | jq
```
`DocumentStatusResponse` includes `active`, `document` metadata (filename, chunks, vectors) and status text.

### 3. Non-streaming chat
```bash
curl -X POST http://localhost:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{
        "message": "Summarize linker cell development",
        "session_id": "1d6210d4-7af1-4bff-b797-0f3e54d99025"
      }'
```
Response (`ChatResponse`):
```json
{
  "response": "...assistant reply...",
  "session_id": "1d6210d4-7af1-4bff-b797-0f3e54d99025"
}
```

### 4. Streaming chat (SSE)
```bash
curl -N -X POST http://localhost:8000/api/chat/stream \
  -H 'Content-Type: application/json' \
  -d '{"message": "Extract reagents for dmd-3", "session_id": null}'
```
See [Streaming Event Reference](#streaming-event-reference) for event taxonomy (`RUN_STARTED`, `AuditEvent`, `TEXT_MESSAGE_*`, `CHUNK_PROVENANCE`, `RUN_ERROR`). The final assistant text arrives inside `TEXT_MESSAGE_CONTENT` followed by `TEXT_MESSAGE_END`. If a Langfuse trace was created, every `TEXT_MESSAGE_*` payload includes `trace_id` for later feedback submission.

### 5. Service + conversation metadata
```bash
curl http://localhost:8000/api/chat/status | jq
curl http://localhost:8000/api/chat/conversation | jq
curl -X POST http://localhost:8000/api/chat/conversation/reset | jq
```
`/conversation` exposes memory stats; reset returns a new `session_id` hint for the next turn.

### 6. Durable history APIs
```bash
# Browse or search sessions
curl http://localhost:8000/api/chat/history | jq
curl "http://localhost:8000/api/chat/history?query=alpha&document_id=<doc-uuid>" | jq

# Fetch, rename, delete, or bulk-delete sessions
SESSION="1d6210d4-7af1-4bff-b797-0f3e54d99025"
curl http://localhost:8000/api/chat/history/$SESSION | jq
curl -X PATCH http://localhost:8000/api/chat/session/$SESSION \
  -H 'Content-Type: application/json' \
  -d '{"title": "Renamed session"}' | jq
curl -X DELETE http://localhost:8000/api/chat/session/$SESSION
curl -X POST http://localhost:8000/api/chat/session/bulk-delete \
  -H 'Content-Type: application/json' \
  -d '{"session_ids": ["session-a", "session-b"]}' | jq
```
`/api/chat/history` returns paginated durable session summaries with optional `query`, `document_id`, and `cursor` filters. Session detail payloads include persisted transcript rows plus `active_document` metadata when the referenced document is available for resume flows. Detail pages are chronological and hold at most 200 messages (`message_limit`); follow `next_message_cursor` until it is `null` to read the whole transcript. The main chat does this whenever it opens a known session (**Resume chat** or returning to Home) and renders the server transcript directly, so browser storage is only a cache; a chat longer than `VITE_AI_CURATION_CHAT_TRANSCRIPT_MAX_PAGES` pages shows an error instead of a partial transcript.

### 7. Durable chat contract note
The durable-chat cutover removed the legacy `/api/chat/config` surface. The supported contract is the durable session and history API above; there is no separate runtime knob endpoint to query.

---

## Document Lifecycle API (`/weaviate/documents`)

All routes are tenant-scoped via the authenticated user’s `sub`. Core response types live in `src/models/api_schemas.py`.

### Common schema snippets
- **`DocumentResponse`**
  - `document_id`, `user_id`, `filename`, `status` (`pending|processing|completed|failed`)
  - `upload_timestamp`, optional processing timestamps
  - `file_size_bytes`, `weaviate_tenant`, optional `chunk_count`, `error_message`
- **`OperationResult`**: `{ "success": bool, "message": str, "document_id": str|null }`

### 1. Upload PDF (multipart)
```bash
curl -X POST http://localhost:8000/weaviate/documents/upload \
  -H 'Content-Type: multipart/form-data' \
  -F file=@/path/to/paper.pdf | jq
```
Returns an immediate `DocumentResponse` while the pipeline continues in the background. Files are stored under `pdf_storage/<cognito-sub>/...` and tied to the PostgreSQL `viewer_pdf_document` table.

### 2. List documents
```bash
curl "http://localhost:8000/weaviate/documents?page=1&page_size=20&search=dmd&sort_by=creationDate&sort_order=desc" | jq
```
Query parameters: `page`, `page_size (≤100)`, `search`, `embedding_status[]`, `sort_by`, `sort_order`, `date_from`, `date_to`, `min_vector_count`, `max_vector_count`. Response includes `documents` plus `total`, `limit`, `offset`.

### 3. Inspect / delete
```bash
DOC_ID="<uuid>"
curl http://localhost:8000/weaviate/documents/$DOC_ID | jq
curl -X DELETE http://localhost:8000/weaviate/documents/$DOC_ID | jq
```
Deletion removes metadata + tenant-scoped files (with ownership validation).

### 4. Processing status & live progress
```bash
curl http://localhost:8000/weaviate/documents/$DOC_ID/status | jq
```
Response:
```json
{
  "document_id": "...",
  "processing_status": "processing",
  "embedding_status": "partial",
  "pipeline_status": {
    "current_stage": "chunking",
    "progress_percentage": 67,
    "message": "Chunking by section headings",
    "stage_results": [ ... ]
  },
  "chunk_count": 412,
  "vector_count": 0
}
```
For real-time monitoring subscribe to SSE:
```bash
curl -N http://localhost:8000/weaviate/documents/$DOC_ID/progress/stream
```
Events are JSON blobs with `stage`, `progress`, `message`, `timestamp`, and `final=true` when the pipeline completes or fails (timeout after 5 minutes).

### 5. Download artifacts
```bash
# Discover availability + sizes
curl http://localhost:8000/weaviate/documents/$DOC_ID/download-info | jq

# Download specific asset (pdf | pdfx_json | processed_json)
curl -OJ http://localhost:8000/weaviate/documents/$DOC_ID/download/pdf
```
Ownership is re-checked against PostgreSQL before any file is read from disk.

### 6. PDF extraction health probe
```bash
curl http://localhost:8000/weaviate/documents/pdf-extraction-health | jq
```
Reports status, upstream HTTP code, and cached payload from the PDF extraction service.

---

## Chunk & Search API

```bash
curl "http://localhost:8000/weaviate/documents/$DOC_ID/chunks?page=1&page_size=10&include_metadata=true" | jq
```
Response (`ChunkListResponse`):
- `chunks`: array of `DocumentChunk` objects (content, `element_type`, `page_number`, `doc_items` with bounding boxes, metadata).
- Only the pieces of the paper's `ready` files are listed and counted; a file still being added is not. A paper that is not the caller's, or an id that is not a UUID, is a 404.
- `pagination`: `{ current_page, total_pages, total_items, page_size }`

Use this endpoint to verify embedding coverage or to reconstruct provenance overlays produced by `/api/chat/stream` (the SSE `CHUNK_PROVENANCE` events reuse the same `doc_items` schema).

Agent document search uses hybrid vector/BM25 retrieval over the `content`
property, optional provider reranking, and optional MMR diversification. Each
ordinary hybrid search defaults to alpha `0.4`, a 50-candidate rerank pool, and
MMR disabled; `WEAVIATE_SEARCH_HYBRID_ALPHA`,
`WEAVIATE_SEARCH_INITIAL_LIMIT`, `WEAVIATE_SEARCH_MMR_ENABLED`, and
`WEAVIATE_SEARCH_MMR_LAMBDA` tune those choices for controlled diagnostics.
Explicit lexical modes still force alpha `0`. Backend Weaviate connections use
`WEAVIATE_QUERY_TIMEOUT_SECONDS` (default `30`, the weaviate-client default) as
the client query timeout. The same timeout also governs batch deletes, tenant
reads, aggregates and HTTP GET requests; connection-init and insert timeouts
keep the library defaults. When a hybrid search hits the gRPC
`DEADLINE_EXCEEDED` deadline or a wrapped gRPC `UNKNOWN` error containing
`connection reset by peer` from server-side embedding retrieval, the backend
retries the identical query once per logical search. Deadlines and resets share
that single retry across all lexical-first attempts. The
`weaviate_hybrid_search_transient_retry` warning is excluded from Sentry event
promotion; terminal failures propagate to the canonical runtime reporter.
Other `UNKNOWN` errors are not retried, and `UNAVAILABLE` retries remain owned
by weaviate-client. Each
search emits a structured `weaviate_retrieval_ranking_audit` log record. The
record contains a query fingerprint, effective alpha, stage timings, and
content-free candidate ranks before reranking, after reranking, and after MMR.
Use `retrieval_search_id` to correlate the stages; the query and chunk text are
deliberately omitted from this audit record. Search-tool and reranker lifecycle
logs use the same fingerprint instead of raw query previews, so ordinary logs
do not become a second store for curator search wording.

The ranking audit is intentionally an operational-log signal: production
operators inspect it in CloudWatch and development operators inspect it in the
configured Compose log backend. It is not copied into Langfuse observations or
surfaced by TraceReview; TraceReview continues to show the search tool input and
returned hits, while detailed configuration and rank movement remain in the
restricted operational logs. Use `retrieval_search_id` to correlate records
within those logs.

At startup, the backend compares an existing `DocumentChunk` collection with
the intended content-only vectorization profile. A
`weaviate_schema_drift` warning reports differences without modifying or
deleting the collection. Correcting that warning requires an explicit,
backed-up reindex during a maintenance window.

Legacy note:
`doc_items` bounding boxes are still useful for chunk-provenance diagnostics, but they are not the canonical evidence-quote highlighting strategy anymore.
The current evidence-navigation design uses the real PDF.js text layer as the viewer-side source of truth; see:
- `docs/plans/2026-03-20-localization-policy.md`
- `docs/design/pdf-evidence-fuzzy-anchoring.md`

---

## Processing Controls

There is no reprocess route. To read a paper with a newer pipeline, delete it
and import or upload it again.

### Re-embed
```bash
curl -X POST http://localhost:8000/weaviate/documents/$DOC_ID/reembed \
  -H 'Content-Type: application/json' \
  -d '{
        "embedding_config": {
          "model_provider": "openai",
          "model_name": "text-embedding-3-small",
          "dimensions": 1536,
          "batch_size": 32
        },
        "batch_size": 32
      }' | jq
```
`embedding_config` is optional; omit to reuse the active setting. Both operations return `OperationResult` and immediately transition the document to `processing` until the background task finishes.

---

## Settings and Schema

### Embedding + database settings
```bash
curl http://localhost:8000/weaviate/settings | jq

curl -X PUT http://localhost:8000/weaviate/settings \
  -H 'Content-Type: application/json' \
  -d '{
        "embedding_config": {
          "model_provider": "openai",
          "model_name": "text-embedding-3-small",
          "dimensions": 1536,
          "batch_size": 64
        }
      }'
```
`PUT` accepts any combination of `embedding_config` and `database_settings`; absent objects mean “no change”. Warnings in the response highlight actions that may require re-embedding or cluster restarts.

### Schema inspection & updates
```bash
curl http://localhost:8000/weaviate/schema | jq

curl -X PUT http://localhost:8000/weaviate/schema \
  -H 'Content-Type: application/json' \
  -d '{"vectorIndexConfig": {"distance": "cosine", "ef": 256}}'
```
Payload validation ensures supported `dataType`s and HNSW parameters. Destructive changes should only occur during maintenance windows.

---

## Health & Monitoring

```bash
curl http://localhost:8000/weaviate/health | jq
curl http://localhost:8000/weaviate/readiness | jq
```
Responses include service version, Cognito configuration flag, and Weaviate diagnostics. Any degraded subsystem flips the HTTP status to 503 with structured details (`checks.api`, `checks.weaviate`).

---

## Feedback API

`POST /api/feedback/submit` (auth required)
```bash
curl -X POST http://localhost:8000/api/feedback/submit \
  -H 'Content-Type: application/json' \
  -d '{
        "session_id": "1d6210d4-7af1-4bff-b797-0f3e54d99025",
        "curator_id": "curator@alliance.org",
        "feedback_text": "The gene expression agent missed negative evidence.",
        "trace_ids": ["70a0a9be91eb4962af80bc4f9972c9b1"]
      }'
```
Immediate response (<500 ms):
```json
{
  "status": "success",
  "feedback_id": "60e82f8d-8b8a-4a18-bebe-ad6a038422ba",
  "message": "Feedback submitted successfully. Report will be processed in background."
}
```
Background processing then stores a compact, redacted Langfuse trace snapshot in `feedback_reports.trace_data` and (when SMTP is configured) emails the developer alias. Trace capture failures do not fail the feedback submission; rows with `trace_ids` receive non-secret error metadata in `trace_data` instead. *_Always pass the `trace_id` from `/api/chat/stream` to guarantee we correlate the right run._*

`GET /api/feedback/{feedback_id}/debug` (auth required) returns read-only debug detail for one feedback report. The response includes feedback metadata, transcript availability, trace IDs, explicit trace-data status (`not_requested`, `missing`, `stale`, `success`, `partial`, `error`, or `capture_status_missing`), redacted trace-data error metadata, and the canonical TraceReview session bundle path:

```text
/api/traces/sessions/{session_id}/export?source=remote
```

The debug response intentionally omits raw trace payloads and full transcript messages.

Read-only deployment verification:
```sql
SELECT
  id,
  session_id,
  trace_ids,
  trace_data IS NOT NULL AS has_trace_data,
  trace_data->>'capture_status' AS capture_status
FROM feedback_reports
WHERE processing_status = 'completed'
  AND jsonb_array_length(trace_ids::jsonb) > 0
ORDER BY created_at DESC
LIMIT 20;
```

Agent Studio chat debug verification:
```sql
SELECT
  session_id,
  turn_id,
  trace_id,
  trace_capture->>'status' AS trace_capture_status,
  tool_call_count,
  debug_context->>'active_tab' AS active_tab,
  agent_workshop_prompt_context->>'context_source' AS workshop_context_source,
  agent_workshop_prompt_context->>'frontend_draft_matches_saved_db' AS workshop_draft_matches_saved
FROM agent_studio_chat_debug_turns
WHERE session_id = '<agent-studio-session-id>'
ORDER BY user_created_at DESC
LIMIT 20;
```
The view exposes compact JSONB metadata only: context IDs, prompt hashes/lengths, custom-agent version timestamps, trace status, and redacted tool-call audit summaries. It intentionally omits raw prompts, tool credentials, and full tool results.

---

## User & Auth Utilities

- `GET /api/users/me` – returns the auto-provisioned PostgreSQL record (`id`, `auth_sub`, `email`, `display_name`, timestamps). Triggers provisioning if the user does not exist.
- `GET /api/auth/login` – redirects to Cognito Hosted UI. Requires browser interaction.
- `GET /api/auth/callback` – exchanges the authorization code and sets the `auth_token` session cookie. Users with only the retired `cognito_token` cookie must sign in again.
- `POST /api/auth/logout` returns JSON with the provider logout URL, or `null` if unavailable.
- `GET /api/auth/logout/redirect` redirects the browser to the provider logout URL or the application root.

Both logout routes attempt to revoke the refresh token and expire the `auth_token` and `auth_refresh` browser cookies. If provider initialization fails, both routes return HTTP 503 and still expire both cookies.

When `DEV_MODE=true` the dependency injects:
```json
{
  "sub": "dev-user-123",
  "email": "dev@localhost",
  "name": "Dev User",
  "cognito:groups": ["developers"]
}
```
Use `/api/users/me` to confirm env parity before running tests.

---

## PDF Viewer Metadata API

The PDF viewer document list, detail, URL-resolution, and content endpoints
require authentication and enforce the same database-user ownership policy for
metadata and PDF bytes. The commands below work without explicit credentials
only when `DEV_MODE=true`. Otherwise, send the `auth_token` session cookie.

```bash
curl http://localhost:8000/api/pdf-viewer/documents | jq
curl http://localhost:8000/api/pdf-viewer/documents/<uuid> | jq
curl http://localhost:8000/api/pdf-viewer/documents/<uuid>/url | jq
```
Responses contain `viewer_url` (the protected
`/api/pdf-viewer/documents/<document-id>/content` route, or `null` for a
text-only document), `page_count`, `file_size`, SHA-256 `file_hash`, and
timestamps for last access. Lists and document-specific operations require
authentication and expose only documents owned by the current database user.
Legacy documents without an owner are not readable; shared-source provenance
does not grant access.

### Per-file routes (a paper's files)

A paper holds one or more files (its main paper and supplements). These routes
use the same login and ownership rules; a file id is resolved only among the
paper's own files, so a file of another paper returns 404.

```bash
curl http://localhost:8000/api/pdf-viewer/documents/<uuid>/files | jq
curl -I http://localhost:8000/api/pdf-viewer/documents/<uuid>/files/<file-uuid>/content
curl http://localhost:8000/api/pdf-viewer/documents/<uuid>/files/<file-uuid>/text | jq
```

- `files` lists every file in tab order: `file_id`, `role` (`main` or
  `supplement`), `display_name`, `display_mode` (`local_pdf`,
  `provider_pdf_proxy` or `text`), `status` (`pending`, `ready` or `failed`),
  `tab_order`, `page_count` (set only for a ready PDF file; a pending file may
  hold a placeholder count, which is never shown), `content_url` (set only for a
  ready PDF file), `text_url` (set only for a ready text file), and `download_url`
  (set only for a ready `local_pdf` or `text` file).
- `GET` the advertised `/api/weaviate/documents/{document_id}/files/{file_id}/download`
  URL to download the original local PDF or converted UTF-8 Markdown as a named
  attachment. `HEAD` returns its headers, and byte ranges return 206. The
  backend serves only owner-local artifacts. An unavailable file returns 404,
  and a request for another owner's paper returns 403.
- `content` serves a ready PDF file's stored bytes as `application/pdf`,
  inline, and honours `Range` requests (206 with `Content-Range`). It returns
  404 for a text file or a file that is not ready.
- `text` returns a ready text file's display blocks, built from its processed
  elements (the text after clean-up, before it is cut into pieces): `heading`
  (with `level`), `paragraph`, `list_item`, `code`, and `table` (its `text` is
  the stored table lines, separator line included; `rows` hold each row's exact
  stored `line`, its `cells` and `is_header`). Every block carries the section
  fields its stored pieces carry (`section_title`, `parent_section`,
  `subsection`, `section_path`): the file's stored section map
  (`hierarchy_metadata.sections`) is applied to its saved elements with the same
  function indexing uses, and a file without a stored map keeps its elements'
  own fields, exactly as its pieces did. A heading's `level` is its depth in the
  file's own headings. It returns 404 for a PDF file or a file that is not
  ready, and 500 for a stored section map of an unknown shape. What a viewer can rely on when locating a quote (an
  exact slice of one stored piece):
  - every row `line` is exactly one line of a stored piece; a table's rows can be
    spread over several pieces, whole rows only;
  - the block texts joined with a blank line (`"\n\n"`) contain every stored
    piece exactly, so a quote can cross two or more blocks;
  - except where an element longer than the chunk limit (1,500 characters) was
    cut at a sentence boundary: there the piece holds a single space where the
    block holds the original whitespace (for example two spaces after a full
    stop), so a quote across that boundary is not found by exact match.

Curation session summaries carry the same `files` list on `document`.
Submissions and exports do not.

---

## Trace Review Claude API

**Base URL**: `http://localhost:8001/api/claude/traces` (TraceReview service on port 8001)

Trace inspection endpoints exposed through a stable route. All responses include serialized-character metadata plus an advisory token estimate. These endpoints are used by the Workflow Analysis feature.

### Context and result selection

Responses include advisory `token_info.serialized_chars` and `estimated_tokens`.
These are measurements, not per-tool quotas. The shared runtime policy counts
actual model requests and compacts context as needed. Selected trace content is
returned exactly. Explicit summary/inventory, named-section, filter and row-page
arguments remain available; follow returned continuations for that selection.
See [Agent context continuation](../guides/AGENT_CONTEXT_CONTINUATION.md).

### Response Schema

All endpoints return:
```json
{
  "status": "success" | "error",
  "data": { ... },
  "token_info": {
    "estimated_tokens": 523,
    "serialized_chars": 2092
  }
}
```

### Langfuse-First Inspection Endpoints

These token-aware compatibility endpoints mirror TraceReview's newer Langfuse-first
inspection API and are the preferred drill-down surface for AI Chat:

| Endpoint | Use |
|----------|-----|
| `GET /api/claude/traces/search` | Find caller-owned traces by `session_id`, trace name, `document_id`, `run_id`, `extraction_id`, or bounded timestamp window. |
| `GET /api/claude/traces/{trace_id}/diagnostic_report` | Concise extraction, builder, tool, validation, and domain-envelope diagnostics. |
| `GET /api/claude/traces/{trace_id}/extraction_timeline` | Ordered extraction events and OpenAI/Agents SDK tool-call observations with filters. |
| `GET /api/claude/traces/{trace_id}/evidence_revisions` | Diagnostics-only evidence quote/provenance revision history and validator scope refusals. |
| `GET /api/claude/traces/{trace_id}/langfuse_tree` | Parent/child observation tree with payload references and usage/cost summaries. |
| `GET /api/claude/traces/{trace_id}/langfuse_reconstruction` | Chronological model/tool/event reconstruction, paginated by `limit`/`offset`. |
| `GET /api/claude/traces/{trace_id}/langfuse_payloads` | Payload inventory with IDs, sizes, hashes, and previews. |
| `GET /api/claude/traces/{trace_id}/langfuse_payload` | Exact chunked payload retrieval by `payload_id` or scope/observation/field. |
| `GET /api/claude/traces/{trace_id}/langfuse_costs` | Token/cost accounting by trace, agent, model, kind, and observation. |
| `GET /api/claude/traces/{trace_id}/langfuse_duplicates` | Duplicate payload fingerprint report. |

Use payload listings before exact payload reads. `langfuse_payload` defaults to a
bounded chunk; use `next_start` to continue through large prompts or tool
results.

### 1. Get Trace Summary (~500 tokens)

**ALWAYS call this first** when analyzing a trace. Provides essential overview with minimal token cost.

```bash
curl -s http://localhost:8001/api/claude/traces/{trace_id}/summary | jq
```

Response:
```json
{
  "status": "success",
  "data": {
    "trace_id": "d3b0a19f2c2df7b2b31dfb7cded3acbd",
    "trace_id_short": "d3b0a19f",
    "trace_name": "pdf-specialist-chat",
    "duration_seconds": 45.2,
    "total_cost": 0.0234,
    "total_tokens": 15420,
    "tool_call_count": 23,
    "unique_tools": ["search_document", "read_section", "transfer_to_pdf_specialist"],
    "has_errors": false,
    "context_overflow_detected": false,
    "timestamp": "2025-01-24T14:00:00Z"
  },
  "token_info": { "estimated_tokens": 487 }
}
```

### 2. Get Tool Calls Summary (~100 tokens per call)

One bounded page of tool-call summaries (no full results). Follow the returned `next_call` to page through remaining calls before drilling into exact fields.

```bash
curl -s "http://localhost:8001/api/claude/traces/{trace_id}/tool_calls/summary?page=1&page_size=10" | jq
```

Response:
```json
{
  "status": "success",
  "data": {
    "total_count": 23,
    "unique_tools": ["search_document", "read_section"],
    "tool_calls": [
      {
        "index": 0,
        "call_id": "call_O3pBietwjqBaDwsUhF21LdtJ",
        "name": "read_section",
        "time": "2025-01-24T14:00:08.802000Z",
        "duration": "2.29s",
        "status": "completed",
        "input_summary": "section_name=Experimental Section",
        "result_summary": "Section found with 2341 characters"
      }
    ],
    "pagination": {
      "page": 1,
      "page_size": 10,
      "total_items": 23,
      "total_pages": 3,
      "has_next": true,
      "has_prev": false
    },
    "next_call": { "trace_id": "d3b0a19f2c2df7b2b31dfb7cded3acbd", "page": 2, "page_size": 10 },
    "has_duplicates": true,
    "duplicate_count": 3
  },
  "token_info": { "estimated_tokens": 2300 }
}
```

### 3. Get Tool Calls (Paginated metadata)

Tool-call metadata and exact-field references with pagination and optional filtering by tool name. Input and result values are retrieved independently with the detail endpoint.

```bash
# Get page 1 with 10 items
curl -s "http://localhost:8001/api/claude/traces/{trace_id}/tool_calls?page=1&page_size=10" | jq

# Filter by tool name
curl -s "http://localhost:8001/api/claude/traces/{trace_id}/tool_calls?tool_name=search_document&page_size=5" | jq
```

Query parameters:
- `page` (default: 1): Page number (1-indexed)
- `page_size` (default and max: configured TraceReview page size): Items per page
- `tool_name` (optional): Filter by tool name

Response includes pagination info:
```json
{
  "status": "success",
  "tool_calls": [
    {
      "call_id": "call_O3pBietwjqBaDwsUhF21LdtJ",
      "name": "read_section",
      "exact_fields": [
        { "field": "input", "field_id": "tool_call:call_O3pBietwjqBaDwsUhF21LdtJ:input", "sha256": "<sha256>", "next_call": { "trace_id": "<trace_id>", "call_id": "call_O3pBietwjqBaDwsUhF21LdtJ", "field": "input", "start": 0, "max_chars": 8000 } },
        { "field": "tool_result", "field_id": "tool_call:call_O3pBietwjqBaDwsUhF21LdtJ:tool_result", "sha256": "<sha256>", "next_call": { "trace_id": "<trace_id>", "call_id": "call_O3pBietwjqBaDwsUhF21LdtJ", "field": "tool_result", "start": 0, "max_chars": 8000 } }
      ]
    }
  ],
  "pagination": {
    "page": 1,
    "page_size": 10,
    "total_items": 23,
    "total_pages": 3,
    "has_next": true,
    "has_prev": false
  },
  "next_call": { "trace_id": "<trace_id>", "page": 2, "page_size": 10 },
  "filter_applied": null,
  "token_info": { "estimated_tokens": 4500 }
}
```

### 4. Get Single Tool Call Exact Field

One exact `input` or `tool_result` field chunk for a specific `call_id`. Follow `next_call` until `complete` is `true`.

```bash
curl -s "http://localhost:8001/api/claude/traces/{trace_id}/tool_calls/{call_id}?field=input" | jq
```

Response:
```json
{
  "status": "success",
  "tool_call": {
    "call_id": "call_O3pBietwjqBaDwsUhF21LdtJ",
    "name": "read_section",
    "time": "2025-01-24T14:00:08.802000Z",
    "duration": "2.29s",
    "model": "gpt-4o-mini-2024-07-18",
    "status": "completed"
  },
  "chunk": {
    "field_id": "tool_call:call_O3pBietwjqBaDwsUhF21LdtJ:input",
    "field": "input",
    "sha256": "<sha256-of-complete-serialized-field>",
    "start": 0,
    "end": 40,
    "complete": true,
    "next_call": null,
    "serialized": "{\"section_name\": \"Experimental Section\"}"
  },
  "token_info": { "estimated_tokens": 180 }
}
```

### 5. Get Conversation Exact Field

One exact user-query or assistant-response field chunk. Request each field independently and follow `next_call` until `complete` is `true`.

```bash
curl -s "http://localhost:8001/api/claude/traces/{trace_id}/conversation?field=user_query" | jq
```

Response:
```json
{
  "status": "success",
  "data": {
    "field": "user_query",
    "chunk": {
      "field_id": "conversation:user_query",
      "field": "user_query",
      "sha256": "<sha256-of-complete-serialized-field>",
      "total_char_count": 40,
      "byte_count": 40,
      "start": 0,
      "end": 40,
      "returned_char_count": 40,
      "complete": true,
      "next_start": null,
      "next_call": null,
      "serialized": "What alleles are mentioned in the paper?"
    },
    "domain_envelope": null
  },
  "token_info": { "estimated_tokens": 112 }
}
```

### 6. Get Trace View (Generic, varies)

Access other analysis views with token metadata.

```bash
# Available views: token_analysis, agent_context, pdf_citations,
#                  document_hierarchy, agent_configs, group_context, trace_summary,
#                  domain_envelope, extraction_timeline, evidence_revisions
curl -s http://localhost:8001/api/claude/traces/{trace_id}/views/pdf_citations | jq
```

### Recommended Analysis Workflow

```bash
TRACE_ID="d3b0a19f2c2df7b2b31dfb7cded3acbd"

# 1. ALWAYS start with summary (cheapest)
curl -s http://localhost:8001/api/claude/traces/$TRACE_ID/summary | jq '.data'

# 2. Get tool calls overview
curl -s http://localhost:8001/api/claude/traces/$TRACE_ID/tool_calls/summary | jq '.data'

# 3. Get extraction/domain-envelope diagnostics when applicable
curl -s http://localhost:8001/api/claude/traces/$TRACE_ID/diagnostic_report | jq '.data'

# 4. Reconstruct chronological model/tool/event flow
curl -s "http://localhost:8001/api/claude/traces/$TRACE_ID/langfuse_reconstruction?limit=100" | jq '.data'

# 5. Find and fetch exact payloads when needed
curl -s "http://localhost:8001/api/claude/traces/$TRACE_ID/langfuse_payloads?sort=largest&limit=10" | jq '.data.payloads[] | {payload_id, byte_count, name, field}'
curl -s "http://localhost:8001/api/claude/traces/$TRACE_ID/langfuse_payload?payload_id=<payload_id>&max_chars=8000" | jq '.data.payload'

# 6. Get each conversation field if analyzing response quality
curl -s "http://localhost:8001/api/claude/traces/$TRACE_ID/conversation?field=user_query" | jq '.data'
curl -s "http://localhost:8001/api/claude/traces/$TRACE_ID/conversation?field=assistant_response" | jq '.data'
```

---

## Workflow Analysis API

**Base URL**: `http://localhost:8000/api/workflow-analysis`

The Workflow Analysis feature analyzes Langfuse traces to identify issues in AI agent behavior. It streams responses via Server-Sent Events (SSE).

### Stream Analysis

```bash
curl -N -X POST http://localhost:8000/api/workflow-analysis/stream \
  -H 'Content-Type: application/json' \
  -d '{
    "trace_id": "d3b0a19f2c2df7b2b31dfb7cded3acbd",
    "user_query": "Why did the agent fail to find the alleles?"
  }'
```

Request body:
- `trace_id` (required): Langfuse trace ID to analyze
- `user_query` (required): Question about the trace behavior

Response: Server-Sent Events stream with these event types:

| Event Type | Description |
|------------|-------------|
| `ANALYSIS_STARTED` | Analysis initiated, includes session info |
| `TEXT_DELTA` | Streaming text chunks from the assistant |
| `TOOL_USE` | The assistant is calling a trace analysis tool |
| `TOOL_RESULT` | Result from trace analysis tool |
| `CONTEXT_OVERFLOW` | Token limit reached, includes recovery suggestions |
| `ANALYSIS_COMPLETE` | Final response, includes full text |
| `ANALYSIS_ERROR` | Error occurred during analysis |

### Available Analysis Tools

The assistant has access to these token-aware tools during analysis:

| Tool | Token Cost | Description |
|------|------------|-------------|
| `search_traces` | varies | Find traces by session/document/run/extraction/name/time |
| `get_trace_summary` | ~500 | Lightweight overview (ALWAYS called first) |
| `get_extraction_diagnostic_report` | bounded | Summary/inventory, then one paged report section |
| `get_extraction_timeline` | bounded | Summary/inventory, then paged ordered events |
| `get_evidence_revisions` | bounded | Summary/inventory, then paged evidence records or scope refusals |
| `get_trace_tree` | bounded | Tree summary, then paged nodes with stable parent/child IDs |
| `get_trace_reconstruction` | bounded | Summary, then paged chronological payload-reference events |
| `get_trace_payloads` | bounded | Summary, then paged payload IDs, sizes, hashes, and previews |
| `get_trace_payload` | chunked | Exact prompt/model/tool payload chunks |
| `get_trace_model_live_context` | bounded | Provider-input totals, then paged observed-call records |
| `get_trace_costs` | bounded | Totals, then one paged agent/model/kind/observation collection |
| `get_trace_duplicates` | bounded | Counts, then paged duplicate groups or payload references |
| `get_tool_calls_summary` | ~100/call | One bounded page of summaries without exact results |
| `get_tool_calls_page` | bounded/varies | Paginated metadata and exact-field references |
| `get_tool_call_detail` | chunked | One exact input or result field chunk |
| `get_trace_conversation` | chunked | One exact user-query or assistant-response field chunk |
| `get_trace_view` | bounded | Summary/inventory, then one paged specialized-view section |
| `get_service_logs` | bounded | Log-page summary plus inclusive timestamp/offset and exact character continuation |
| `submit_prompt_suggestion` | N/A | Submit system prompt improvements |

When rerank events match the current filters, `get_extraction_timeline` and
`get_extraction_diagnostic_report` list `document_search_rerank` in `collections`.
Use `section=document_search_rerank` to read just those events in timeline order.
Follow `page.next_call` until it is null. The same `rerank` fields also appear
on the corresponding rows in `section=timeline`.

### Context Overflow Handling

If the assistant exceeds its configured context limit, the stream emits a `CONTEXT_OVERFLOW` event:

```json
{
  "type": "CONTEXT_OVERFLOW",
  "message": "I've hit my token limit for this conversation.",
  "recovery_hint": "Try a lighter-weight tool call: use get_trace_summary instead of full views...",
  "suggested_tools": [
    "get_trace_summary - lightweight overview (~500 tokens)",
    "get_tool_calls_summary - summaries only, no full results",
    "get_tool_calls_page with page_size=5 - smaller batches"
  ]
}
```

### Example: Full Analysis Session

```bash
# 1. First, create a chat to generate a trace
curl -N -X POST http://localhost:8000/api/chat/stream \
  -H 'Content-Type: application/json' \
  -d '{"message": "What alleles are in the paper?", "session_id": null}'
# Note the trace_id from TEXT_MESSAGE events

# 2. Analyze the trace with the configured assistant
TRACE_ID="<trace_id from step 1>"
curl -N -X POST http://localhost:8000/api/workflow-analysis/stream \
  -H 'Content-Type: application/json' \
  -d "{
    \"trace_id\": \"$TRACE_ID\",
    \"user_query\": \"Did the agent search efficiently? Were there duplicate calls?\"
  }"
```

---

## Ontology CLI

There are **no `/api/ontologies` HTTP routes** yet. Use the CLI shipped in `backend/cli/ontology.py` for loading, listing, or deleting ontologies directly via SQL.

### Examples
```bash
# Load an OBO file
python -m cli.ontology load --path data/doid.obo --name "Disease Ontology"

# List (optionally filter / paginate / JSON)
python -m cli.ontology list --filter disease --limit 20 --json

# Inspect or delete by UUID
python -m cli.ontology get --id <uuid> --json
python -m cli.ontology delete --id <uuid>
```
Keep this distinction in mind when designing LLM tests—ontology operations must shell out to the CLI.

---

## Streaming Event Reference

### Chat SSE (`POST /api/chat/stream`)
Events are emitted line-by-line as `data: <json>`. Key event types:

| Event `type` | Description |
|--------------|-------------|
| `RUN_STARTED` | Kick-off marker containing `session_id` and placeholder `runId`. |
| `CREW_START`, `TASK_START`, `TASK_COMPLETED`, `TOOL_START`, `TOOL_END`, `LLM_START`, `LLM_END` | Structured audit events produced by `ProgressEventListener`. Each payload includes `timestamp`, `sessionId`, and `details` (crew/task/tool name, friendly text, optional tokens/cost). |
| `TEXT_MESSAGE_START` | Marks the beginning of the assistant’s textual reply. Contains `messageId`, `session_id`, `trace_id`. |
| `TEXT_MESSAGE_CONTENT` | The complete assistant response (single payload) plus `trace_id`. |
| `TEXT_MESSAGE_END` | Signals completion of text streaming. |
| `CHUNK_PROVENANCE` | Per-chunk overlays: `{ document_id, chunk_id, doc_items: [...] }` for highlighting in the viewer. A `read_section` or `read_subsection` call emits one event for the whole read, with `chunk_id` set to `section:<requested section name>` and the geometry of every passage it returned. |
| `RUN_ERROR` | Only emitted when upstream processing fails; contains a human-readable error `message`. |

### Document progress SSE (`GET /weaviate/documents/{id}/progress/stream`)
Payload example:
```json
{
  "stage": "chunking",
  "progress": 55,
  "message": "Chunking by section headings",
  "timestamp": "2025-01-24T15:02:10.101201",
  "final": false
}
```
When `final=true` the document either finished (`stage=completed`, `progress=100`) or failed (message includes reason). Timeouts emit `{ "stage": "timeout", ... }` after ~5 minutes of inactivity.

Handle both streams with resilient parsers—events are newline-separated but may batch multiple `data:` lines per TCP frame.

---

## End-to-End Workflows

### Workflow A – Upload, monitor, and interrogate a PDF
1. **Upload PDF**
   ```bash
   UPLOAD=$(curl -s -X POST http://localhost:8000/weaviate/documents/upload \
     -F file=@sample_fly_publication.pdf)
   DOC_ID=$(echo "$UPLOAD" | jq -r '.document_id')
   ```
2. **Watch processing**
   ```bash
   curl -N http://localhost:8000/weaviate/documents/$DOC_ID/progress/stream
   ```
   Continue until a `final:true` event arrives.
3. **Load document into chat context**
   ```bash
   curl -X POST http://localhost:8000/api/chat/document/load \
     -H 'Content-Type: application/json' \
     -d "{\"document_id\": \"$DOC_ID\"}"
   ```
4. **Create session + stream a question**
   ```bash
   SESSION=$(curl -s -X POST http://localhost:8000/api/chat/session | jq -r '.session_id')
   curl -N -X POST http://localhost:8000/api/chat/stream \
     -H 'Content-Type: application/json' \
     -d "{\"message\": \"Summarize mab-3 expression\", \"session_id\": \"$SESSION\"}"
   ```
5. **Persist trace for feedback**
   Grab the `trace_id` from `TEXT_MESSAGE_*` events; pass it to `/api/feedback/submit` later if you want to audit the run.

### Workflow B – Submit curator feedback referencing Langfuse trace
```bash
TRACE_ID="<from TEXT_MESSAGE events>"
SESSION_ID="<chat session uuid>"

curl -X POST http://localhost:8000/api/feedback/submit \
  -H 'Content-Type: application/json' \
  -d "{\"session_id\": \"$SESSION_ID\", \"curator_id\": \"tester@example.org\", \"feedback_text\": \"Agent chose wrong reagent.\", \"trace_ids\": [\"$TRACE_ID\"]}"
```

---

## Status & Error Reference

### Processing + embedding statuses
| Field | Enum | Description |
|-------|------|-------------|
| `processing_status` | `pending`, `processing`, `parsing`, `chunking`, `embedding`, `storing`, `completed`, `failed` | Current high-level pipeline state (from `src/models/document.py`). |
| `embedding_status` | `pending`, `processing`, `completed`, `failed`, `partial` | Embedding coverage across chunks. |
| `pipeline_status.current_stage` | `pending`, `upload`, `parsing`, `chunking`, `embedding`, `storing`, `completed`, `failed` | Fine-grained tracker stage (see `src/models/pipeline.py`). |

### Typical HTTP responses
| Code | Meaning / common cause |
|------|------------------------|
| 200 | Successful GET/POST returning JSON. |
| 201 | File uploaded (`/weaviate/documents/upload`). |
| 202 | Background task scheduled (rare; most ops return 200 + message). |
| 204 | Successful deletion with no payload. |
| 400 | Bad request (invalid strategy, unsupported file type, etc.). |
| 401 | Missing/invalid Cognito token when `DEV_MODE=false`. |
| 403 | Document owned by another tenant. |
| 404 | Document/chunk not found or deleted. |
| 409 | Document still processing; re-embed refused. |
| 422 | FastAPI validation error (body/body field missing). |
| 500 | Unexpected backend failure (see `detail`). |
| 503 | Downstream dependency down (`/weaviate/health`, Cognito misconfig). |

Most FastAPI errors follow the default shape:
```json
{ "detail": "Error message" }
```
while domain-level operations return `OperationResult` with structured `error` payloads when applicable.

---

## Appendix & Resources

### Main Application (port 8000)
- **Swagger UI**: http://localhost:8000/docs
- **ReDoc**: http://localhost:8000/redoc
- **Langfuse dashboard** (when running via docker-compose): http://localhost:3000

### Trace Review Tool (port 8001)
- **Trace Review Web UI**: http://localhost:3001
- **Trace Review API**: http://localhost:8001
- **API Documentation**: See `docs/traces/TRACE_REVIEW_API.md` for complete trace review API documentation

### Development Resources
- **Scripts**: `scripts/testing` contains sample ingestion scripts used by CI.
- **Source references**:
  - Main API routers: `backend/src/api/*.py`
  - API schemas: `backend/src/models/api_schemas.py`
  - Pipeline tracker: `backend/src/lib/pipeline/tracker.py`
  - Trace Review: `trace_review/backend/src/` (analyzers, services, API)
  - Trace documentation: `docs/traces/TRACE_REVIEW_API.md`

Armed with the instructions above, an automated agent can:
1. Stand up the stack (DEV mode or Cognito-authenticated).
2. Upload and process PDFs, watching progress via SSE.
3. Load processed docs into the chat orchestrator, stream responses, and capture Langfuse traces.
4. Re-embed as needed, download structured outputs, and file curator feedback with trace IDs.
5. Validate chunk provenance and settings to ensure regression coverage.

## Project-shared curation flows

Flows are private on creation, including all flows migrated from before project
sharing. The flow owner controls editing, deletion and visibility. Sharing uses
the owner's earliest project membership, matching the agent-sharing selection
rule; sharing without project membership returns HTTP 422.

| Endpoint | Authorization and behavior |
| --- | --- |
| `GET /api/flows` | Paginated active owned and project-shared flows visible to the caller; `total` uses the same visibility filter. |
| `GET /api/flows/{flow_id}` | Owner or current member of the shared project. |
| `POST /api/flows/{flow_id}/share` | Owner only. Body `{"visibility":"project"}` shares; `{"visibility":"private"}` unshares and clears `project_id`/`shared_at`. |
| `POST /api/flows/{flow_id}/clone` | Visible caller. Body `{}` generates `Name (Copy)`, then `Name (Copy 2)`; `{"name":"My flow"}` chooses an explicit name. Returns 201 with a new private flow owned by the caller, with zero execution count and no last execution timestamp. Active name collisions return 409. |
| `PUT /api/flows/{flow_id}` and `DELETE /api/flows/{flow_id}` | Owner only, including for shared flows. Deletion remains soft. |
| `POST /api/chat/execute-flow` | Owner or current member of the shared project, subject to existing agent, document and session access checks. |

Both summary and full responses include `user_id` (owner), `is_owner` (relative
to the caller), `visibility`, nullable `project_id`, and nullable `shared_at`.
Inactive flows return 404; unauthorized access to an active flow returns 403.
Unsharing or removing project membership revokes subsequent shared access.

Sharing a flow does not share its agents or their private prompts. Full reads
resolve agent metadata with the viewer's identity and current groups; unavailable
references appear as critical validation warnings. Cloning rejects unavailable
dependencies with 422 and execution rejects them with 403. The owner can repair
the source by selecting available agents. Execution continues to use the caller's
identity for documents, sessions, evidence and outputs. Flow sharing grants no
access to source execution history, evidence exports or batches.

### Flow evidence downloads

The run owner can download evidence with
`GET /api/flows/runs/{flow_run_id}/evidence/export`. Set the `format` query
parameter to `csv`, `tsv` or `json`. CSV and TSV include one row
per evidence record in each step. A record used in two steps appears twice
but counts once toward the JSON total.

After `evidence_record_id`, both tabular formats append `file_id`, `file_name`,
`source_span_ids` and `source_fragments`, in that order. Use the file ID and
name to distinguish the same page number in different files. Parse the CSV
or TSV first, then decode each nonblank span or fragment cell as a JSON array.
Array order and each fragment's own file details match the JSON download,
even when fragments come from multiple files.

Cells stay blank for null or missing values, including empty arrays omitted
during normalization. Downloads never infer a file or page. Historical text
imports keep the same page-one suppression as JSON.

## Authenticated user provisioning

`last_login` is sampled most-recent authenticated activity, not a record of every
request or only interactive sign-in. `USER_ACTIVITY_WRITE_INTERVAL_SECONDS`
(default 300 seconds) limits unchanged-user writes. Null timestamps are filled;
changed normalized email/name fields, including clearing them, persist immediately
and also advance activity. Naive legacy timestamps mean UTC. Future timestamps
are preserved until wall time catches up plus the interval; slower workers never
move a newer timestamp backwards. Timestamp eligibility is rechecked by SQL, so
concurrent stale reads cannot overwrite a newer activity value. Profile claims
have no provider revision and are synchronized in database write order.

Authentication and authoritative SQL lookup still run on every invocation. Warm
unchanged provisioning performs no commit/refresh. Its read transaction remains
open until its owner closes it; this optimization does not eliminate database
reads or change pool sizing. Synchronous `provision_user(db, principal)` retains
the caller-owned Session contract: call it before caller mutations, and retain
explicit commits for those mutations. First-login insertion arbitrates only the
unique `auth_sub` conflict in PostgreSQL; unrelated integrity failures still fail.
Default-project membership and a newly inserted user commit together.

Async auth, users, batch, document, PDF-job, chat, flow, Agent Studio and
curation workspace API provisioning uses
`await provision_user_async(principal)`. The worker creates, uses and closes its
own Session and returns frozen `ProvisionedUser` scalars (`id`, `auth_sub`,
`email`, `display_name`, `created_at`, `last_login`, `is_active`); it never returns
ORM relationships. Request Sessions remain with their caller. Cancellation does
not interrupt a running worker's cleanup. PDF SSE provisions once at connection
setup; subsequent stream-loop/session changes belong to the stream tickets.
Upload intake and identifier import services await the same provisioning boundary;
their document persistence Sessions remain with the caller. Flow ownership and
Agent Studio catalog/prompt helpers also await provisioning; their subsequent
queries and mutations still use the request Session on the request thread.
Synchronous viewer, generic profile and onboarding consumers retain the
synchronous boundary in their owner context. This does not change authentication,
role/group checks, deactivation policy, tenant mapping or ownership filtering.

Tenant success is separate from activity sampling. Both collections must complete
before a success is retained for `USER_TENANT_CACHE_TTL_SECONDS` (default 300),
measured with a monotonic clock starting at completion. Partial failures remain
retryable on the next request; duplicate tenant creates converge. SQL users stay
provisioned even when Weaviate fails. A sanitized failure is reported to Sentry.
`USER_TENANT_CACHE_MAX_ENTRIES` (default 1024) bounds retained successes and,
separately, distinct in-flight owners. Same-key misses share one attempt; unrelated
keys can provision concurrently. Entries contain no users, Sessions, credentials
or authorization decisions, and are keyed by connection identity, authenticated subject and tenant name.
Each process/worker has its own cache; this is not a distributed lock.

After out-of-band tenant or collection resets, either restart **all** backend
workers, or invoke
`src.services.tenant_provisioning_cache.invalidate_tenant_provisioning_cache()`
in each worker after the reset. Otherwise the first request after TTL expiry
repairs provisioning. Supported connection replacement/close functions invalidate
the cache. Invalidation keeps active owners registered but prevents their stale
completion from repopulating success. No new schema-admin workflow is introduced.
Zero interval writes each request; zero TTL disables retained successes. Negative
interval/TTL values clamp to zero, capacity clamps to at least one, and malformed
values use the documented defaults. Five-minute defaults trade bounded timestamp
and reset freshness for fewer polling writes/remote operations; capacity bounds
per-worker memory while accommodating 1024 recently active identities.

Deterministic validation lives in `tests/unit/services/test_user_service.py`,
`test_tenant_provisioning_cache.py`, `test_user_provisioning_async.py`, and
`tests/integration/persistence/test_user_provisioning.py`. Inspected baseline:
one commit, one refresh and two successful tenant creates for each unchanged
invocation. Warm path: zero provisioning commits/refreshes/tenant creates, with
an authoritative SQL lookup retained. These are operation counts, not measured
production latency or throughput improvements.
