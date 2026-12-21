# Trace Review - Langfuse Trace Analysis Tool

A Docker-based, web-accessible developer tool for comprehensive analysis of Langfuse traces from AI curation sessions. Features a beautiful Material-UI interface with multi-dimensional analysis across organized views.

## Features

- **Single Trace ID Input**: Paste a trace ID and instantly view comprehensive analysis
- **4 Core Views** (Phase 1):
  - **Summary**: Quick stats with cards (duration, cost, tokens, observations)
  - **Conversation**: User query + assistant response with copy buttons
  - **Tool Calls**: Chronological list with reasoning, URLs, methods, status
  - **Supervisor Routing**: Routing decision visualization with plans and metadata
- **In-Memory Caching**: Fast switching between views (< 50ms after initial load)
- **Dev Mode Authentication**: Bypass authentication for local development
- **Clean MUI Interface**: Matches existing curation site theme with left sidebar navigation

## Tech Stack

### Frontend
- React 18 + TypeScript
- Vite (build tool)
- Material UI v9
- Axios (HTTP client)

### Backend
- FastAPI (Python 3.11+)
- Langfuse Python SDK
- In-memory cache with TTL

## Quick Start

### Prerequisites
- Docker & Docker Compose
- Langfuse server running (or access to Langfuse API)

### 1. Setup Environment

Create the standalone deployment file outside the repository:

```bash
mkdir -p ~/.agr_ai_curation/trace_review
cp trace_review/backend/.env.example ~/.agr_ai_curation/trace_review/.env
chmod 600 ~/.agr_ai_curation/trace_review/.env
```

For local development, set the following values in that file:

```bash
# Langfuse Configuration
LANGFUSE_PUBLIC_KEY=pk-lf-xxx
LANGFUSE_SECRET_KEY=sk-lf-xxx

# IMPORTANT: Use host.docker.internal for Langfuse running on host machine
# This allows the backend container to reach Langfuse on your host
LANGFUSE_HOST=http://host.docker.internal:3000

# For remote Langfuse servers, use the actual URL:
# LANGFUSE_HOST=https://cloud.langfuse.com

# Development Mode (bypass authentication)
DEV_MODE=true
AUTH_PROVIDER=dev

# Cache Configuration
CACHE_TTL_HOURS=1
```

**Important Notes:**
- `host.docker.internal` works on Docker Desktop (Mac/Windows) to access services on the host machine
- On Linux, you may need to use `--add-host=host.docker.internal:host-gateway` in docker-compose.yml or use your host's IP address
- If Langfuse is running in Docker, use the service name from its docker-compose network

### 2. Start Services

```bash
cd trace_review
docker compose --env-file "$HOME/.agr_ai_curation/trace_review/.env" up -d
```

The standalone stack uses this explicit Compose interpolation file, with exported
shell variables taking precedence. `backend/.env` is not a service configuration
input. From the repository root, `make trace-review-standalone` uses the same file.
For OIDC or Cognito, set `AUTH_PROVIDER` and its provider settings in the file,
set `DEV_MODE=false`, and register this service's `OIDC_REDIRECT_URI` or
`COGNITO_REDIRECT_URI` separately from the main application's callback. Set
`SECURE_COOKIES=true` when serving over HTTPS.

This will start:
- **Frontend**: http://localhost:3001
- **Backend**: http://localhost:8001

### 3. Use the Tool

1. Open browser to http://localhost:3001
2. Paste a Langfuse trace ID into the input field
3. Click "Analyze" or press Enter
4. Navigate between views using the left sidebar
5. Copy text using the copy buttons in each view

## Project Structure

```
trace_review/
├── backend/
│   ├── src/
│   │   ├── analyzers/          # Trace analysis logic
│   │   │   ├── conversation.py
│   │   │   ├── tool_calls.py
│   │   │   └── supervisor_routing.py
│   │   ├── api/                # FastAPI endpoints
│   │   │   ├── auth.py
│   │   │   └── traces.py
│   │   ├── models/             # Pydantic models
│   │   ├── services/           # Core services
│   │   │   ├── cache_manager.py
│   │   │   └── trace_extractor.py
│   │   └── main.py             # FastAPI app
│   ├── Dockerfile              # Local development image
│   ├── Dockerfile.prod         # Published standalone image
│   ├── requirements.txt        # Runtime dependencies
│   └── requirements-test.txt   # Test-only dependencies
├── frontend/
│   ├── src/
│   │   ├── components/         # Reusable components
│   │   ├── views/              # View components
│   │   │   ├── SummaryView.tsx
│   │   │   ├── ConversationView.tsx
│   │   │   ├── ToolCallsView.tsx
│   │   │   └── SupervisorRoutingView.tsx
│   │   ├── services/           # API client
│   │   ├── theme/              # MUI theme config
│   │   ├── types/              # TypeScript types
│   │   ├── App.tsx             # Main app component
│   │   └── main.tsx            # Entry point
│   ├── Dockerfile
│   ├── nginx.conf
│   ├── package.json
│   └── vite.config.ts
├── docker-compose.yml
├── .env.example
└── README.md
```

## API Endpoints

### Authentication
- `POST /api/auth/dev-bypass` - Dev mode authentication bypass

### Trace Analysis
- `POST /api/traces/analyze` - Analyze a trace (checks cache, fetches from Langfuse if needed)
- `GET /api/traces/search` - Search Langfuse traces by session/user/name or trace metadata such as document/run/extraction ID
- `GET /api/traces/{trace_id}/tree` - Fetch a complete Langfuse trace, observations, scores, and parent/child observation tree
- `GET /api/traces/{trace_id}/reconstruction` - Return ordered trace/model/tool/event reconstruction
- `GET /api/traces/{trace_id}/reconstruction.ndjson` - Export ordered reconstruction as NDJSON
- `GET /api/traces/{trace_id}/payloads` - List input/output payloads with sizes, hashes, previews, and payload IDs
- `GET /api/traces/{trace_id}/payload` - Retrieve one exact trace or observation input/output payload, with optional chunking
- `GET /api/traces/{trace_id}/costs` - Summarize token and cost usage by trace, agent, model, and event kind
- `GET /api/traces/{trace_id}/duplicates` - Report repeated payload fingerprints across trace and observation IO
- `GET /api/traces/{trace_id}/views/{view_name}` - Get specific view data

**0.12.0 section reads and outlines.** A section read the model can correct
returns no passages but an `error_code` (`section_not_found`,
`section_ambiguous`, `unknown_file`) and the exact names; the `tool_calls` view
labels such results ("Answer: ...") and counts each code (`section_answers`).
The `document_hierarchy` view reads the per-file outline (`files`, each with its
role, kind, chunk range and sections; `files_being_added` when the outline said
files were still being added) and still reads the one-file outline of older
traces.

**Available Views**: `summary`, `conversation`, `tool_calls`, `pdf_citations`, `token_analysis`, `agent_context`, `trace_summary`, `document_hierarchy`, `agent_configs`, `group_context`, `domain_envelope`, `extraction_timeline`, `evidence_revisions`

**Document search reranking.** The extraction timeline and diagnostic report
group `document_search.rerank` events under `document_search_rerank.events`.
On the `extraction_timeline` and `diagnostic_report` API endpoints, request
`section=document_search_rerank` to page through those events in timeline order.
The collection appears only when reranks match the current filters.
Each entry's `rerank` summary shows the provider, model, rubric version, outcome,
candidate and result counts, filter settings, top score, duration and token usage.
Check `outcome` alongside `kept_count`. A completed call can filter out every
candidate. Null token counts mean usage was unavailable.

**Section reads in two shapes.** A `read_section` or `read_subsection` result in
a trace is what the model received, not the application's stored result.
Traces recorded before the numbered-passage release hold one joined `content`
string with `section_title` (or `parent_section` and `subsection`). Later traces
hold `requested_section`, `matched_sections` (until 0.12.0; from 0.12.0 `file`,
the one file read, since names are exact) and a `passages` list, where each
passage's `text` is numbered lines, `[span_index] sentence`, with a sentence's
later lines indented four spaces. TraceReview reads both shapes
(`backend/src/analyzers/document_read_results.py`): the `tool_calls` view shows
the section fields with the numbered text as the model saw it and labels the
result's `shape`, and the `pdf_citations` view removes the span numbers before it
looks for citation markers and bibliography entries, so they are never counted.
Bibliography entry numbers from numbered reads are approximate: the numbered
view puts each sentence on its own line, so a sentence of a reference list that
starts with a year can be counted as an entry.
A document read whose output cannot be decoded is left out of that analysis and
listed by call in `citation_number_diagnostics.undecodable_reads`; the rest of
the trace is still analysed. The decoder is kept in step with the application's
renderer by a shared fixture, `trace_review/backend/tests/fixtures/numbered_document_view.json`,
written and checked by the backend test
`backend/tests/unit/lib/packages/alliance/test_numbered_view_fixture.py`.

Trace search preserves the legacy oldest-first trace ordering. Under Langfuse
v4 it reconstructs each reference from v2 observations: the earliest root
timestamp identifies the trace, latency spans the complete observation group,
cost is the sum of observation costs, and `html_path` is derived from the
observation project ID. Searches that reach either the configured observation
scan limit or the shared discovery-and-hydration request limit are explicitly
returned as partial rather than claiming a complete page. Pagination stops at
the end of that local partial result window instead of repeating a cursor.

## Development

### Backend Tests

From the repository root, run the complete TraceReview backend suite with:

```bash
docker compose -f trace_review/docker-compose.yml run --rm --build backend-tests
```

The test image installs pytest at build time and uses only local fixtures and
test defaults. It does not require Langfuse, VPN access, or real credentials.
The test service is behind a Compose profile, so it is not started by the
ordinary TraceReview development stack.

### Local Development (Without Docker)

**Backend:**
```bash
cd trace_review/backend

# Create virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Set environment variables (use localhost for Langfuse on host)
export LANGFUSE_PUBLIC_KEY=pk-lf-xxx
export LANGFUSE_SECRET_KEY=sk-lf-xxx
export LANGFUSE_HOST=http://localhost:3000
export DEV_MODE=true
export CACHE_TTL_HOURS=1

# Run locally
uvicorn src.main:app --reload --port 8001
```

**Frontend:**
```bash
cd trace_review/frontend

# Install dependencies
npm install

# Run dev server (proxy configured for localhost:8001)
npm run dev
```

The frontend dev server will automatically proxy API requests to `http://localhost:8001` when running locally.

### Docker Development

For development with auto-reload in Docker:
```bash
# Backend and frontend will hot-reload on file changes
docker compose --env-file "$HOME/.agr_ai_curation/trace_review/.env" up
```

### Build for Production

```bash
# Build the published backend image from the repository root
docker build -f trace_review/backend/Dockerfile.prod -t trace-review-backend:prod .

# Run the local standalone stack
docker compose --env-file "$HOME/.agr_ai_curation/trace_review/.env" -f trace_review/docker-compose.yml up -d
```

The main repository's standalone Compose stack pulls the published backend image
from `public.ecr.aws/v4p5b7m9/agr-ai-curation-trace-review-backend`. The
separate `trace_review/docker-compose.yml` file remains the source-build path
for local development and troubleshooting.

## Cache Behavior

- **Cache TTL**: 1 hour (configurable via `CACHE_TTL_HOURS`)
- **Cache Hit**: Instant response (< 50ms)
- **Cache Miss**: Fetches from Langfuse, analyzes, caches (< 2 seconds)
- **Cache Storage**: In-memory (cleared on server restart)

## Performance Targets

- Initial trace analysis: **< 2 seconds** (cache miss)
- View switching: **< 50ms** (cache hit)
- UI response: **< 100ms** (instant visual feedback)

## Troubleshooting

### Backend can't connect to Langfuse
**Symptom:** Error connecting to Langfuse, "Connection refused" or timeout errors

**Solutions:**
- **Docker Desktop (Mac/Windows):** Use `LANGFUSE_HOST=http://host.docker.internal:3000` in `.env`
- **Linux:** Add this to `docker-compose.yml` under the `backend` service:
  ```yaml
  extra_hosts:
    - "host.docker.internal:host-gateway"
  ```
  Then use `LANGFUSE_HOST=http://host.docker.internal:3000`
- **Alternative for Linux:** Use your host's IP address instead: `LANGFUSE_HOST=http://192.168.1.x:3000`
- **Langfuse in Docker:** If Langfuse is also running in Docker, use the service name or create a shared network

### Backend won't start
- Check Langfuse credentials in `.env`
- Verify Langfuse server is accessible from within container
- Check logs: `docker compose logs backend`
- Verify `.env` file exists and is properly formatted

### Frontend can't connect to backend
- Verify backend is running: `curl http://localhost:8001`
- Verify health endpoint: `curl http://localhost:8001/health`
- Check browser console for CORS errors
- Ensure ports 3001 and 8001 are not in use
- For local dev: Ensure backend is on `http://localhost:8001`

### Frontend build fails
- Ensure you have Node.js 24 LTS installed
- Run `npm install` in the frontend directory
- Check `docker compose logs frontend` for build errors

### Trace not found
- Verify trace ID is correct (32-char hex from Langfuse)
- Check Langfuse server connectivity
- Ensure API credentials have read access to traces

## Future Enhancements (Phase 2+)

- **LLM Calls & Costs View**: Token usage charts with Recharts
- **SQL Queries View**: Syntax-highlighted queries
- **Observations View**: Hierarchical tree structure
- **Performance Metrics View**: Latency breakdown charts
- **Raw JSON Viewer**: Collapsible JSON with react-json-view
- **Trace History**: Recently analyzed traces in sidebar
- **Export Functionality**: Download traces as JSON
- **AWS Cognito Authentication**: Production auth (currently dev mode only)

## License

Internal tool for FlyBase/Alliance development use.

## Support

For issues or questions, contact the development team.
