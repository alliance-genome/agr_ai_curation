# KANBAN-2112 Langfuse SDK and Server Upgrade Evidence

Recorded on 2026-12-07 for the v0.14.0 Langfuse Python SDK (`4.7.1 -> 4.18.0`), OpenTelemetry (`1.42.1 -> 1.45.2`), and Langfuse server/worker (`4.21.0 -> 4.84.0`) upgrade.

## 1. Python SDK and OpenTelemetry Lock Changes

`backend/requirements.txt` now specifies `langfuse>=4.18.0,<5.0.0`, and `backend/requirements.lock.txt` was regenerated in a clean `python:3.11-slim` container with unrelated pins held at their existing versions (`pip check` clean; `openai`, `openai-agents`, `openinference-*`, `urllib3`, and `packages/alliance/requirements/runtime.lock.txt` unchanged).

| Package | Previous | Updated | Notes |
| --- | --- | --- | --- |
| `langfuse` | `4.7.1` | `4.18.0` | Final 4.x release (2026-10-14; 5.x out of scope). |
| `opentelemetry-api` | `1.42.1` | `1.45.2` | Published 2026-10-29; clears `CVE-2026-114603` (fixed 1.45.1) and `CVE-2026-126360` (fixed 1.45.2). |
| `opentelemetry-sdk` | `1.42.1` | `1.45.2` | Matched 1.45.2 release. |
| `opentelemetry-exporter-otlp-proto-http` | `1.42.1` | `1.45.2` | Includes 64 MiB default `max_request_size` cap inherited by `LangfuseSpanExporter`. |
| `opentelemetry-exporter-otlp-proto-common` | `1.42.1` | `1.45.2` | Matched 1.45.2 release. |
| `opentelemetry-proto` | `1.42.1` | `1.45.2` | Matched 1.45.2 release. |
| `opentelemetry-instrumentation` | `0.63b1` | `0.66b2` | Matched 1.45.2 companion release. |
| `opentelemetry-semantic-conventions` | `0.63b1` | `0.66b2` | Matched 1.45.2 companion release. |
| `opentelemetry-exporter-http-transport` | *(new)* | `0.66b2` | Required by `opentelemetry-exporter-otlp-proto-http==1.45.2`. |
| `opentelemetry-exporter-otlp-common` | *(new)* | `0.66b2` | Required by `opentelemetry-exporter-otlp-proto-http==1.45.2`. |

### SDK 4.8.0–4.18.0 API Audit

Reviewed all `langfuse/langfuse-python` releases from `v4.8.0b1` through `v4.18.0` against backend call sites (`runner.py`, `langfuse_client.py`, `langfuse_exporter.py`, `tool_surface.py`, `openai_runtime.py`, `review_observability.py`, `extraction_trace_events.py`, `provider_usage.py`):

- `start_as_current_observation(...)`, `propagate_attributes(...)`, `create_event(...)`, `set_current_trace_io(...)`, `auth_check()`, `flush()`, and `Langfuse(..., span_exporter=LangfuseSpanExporter(...))` remain signature- and behavior-compatible with no code shims required.
- Relevant upstream fixes absorbed: `4.8.1` metadata coercion in `propagate_attributes`; `4.9.1` Responses tools/streamed tool calls; `4.14.2` deferred span end on cancelled generators; `4.14.6` OTEL trace memory leak fix; `4.15.4`–`4.15.5` Pydantic secret masking and nested `NaN`/`Inf` sanitization; `4.16.0` 64 MiB OTLP batch cap.
- Custom exporter adjustments for OTel `1.45.2` (`backend/src/lib/observability/langfuse_exporter.py`):
  - Normalized `base_url.rstrip("/")` / `path.strip("/")` join so trailing slashes on a prefixed base URL or export path cannot emit `//` or a trailing `/`, which Next.js redirects with HTTP 308 and OTel `1.45.2` `_OTLPHTTPClient` treats as `200 <= status < 400` without following redirects.
  - Surfaced the 64 MiB serialized batch cap via `LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES` (default `67108864`, `0` disables) in `config.py`, `.env.example`, `env.standalone`, and both Compose files (`backend` and `benchmark_worker`), passed directly to `OTLPSpanExporter(max_request_size=...)`.

### Security Audit (`pip-audit`)

Running `pip-audit --disable-pip --no-deps -r backend/requirements.lock.txt --aliases --desc=off` in an isolated Python 3.11 environment confirms zero `opentelemetry-api` advisories remain (both `CVE-2026-114603` / `GHSA-xcq7-p3pf-p88h` and `CVE-2026-126360` / `GHSA-mf5v-w3w3-f6cg` are resolved):

```text
Found 3 known vulnerabilities in 2 packages
Name        Version ID              Fix Versions Aliases
----------- ------- --------------- ------------ -----------------------------------
ecdsa       0.19.2  PYSEC-2026-1325              CVE-2024-23342, GHSA-wj6h-64fc-37mp
ecdsa       0.19.2  PYSEC-2026-1325              CVE-2024-23342, GHSA-wj6h-64fc-37mp
python-jose 3.5.0   PYSEC-2026-4298              CVE-2026-85394, GHSA-3qf3-8w2g-rqmx
```

Only the two previously documented upstream-unfixed `agr-cognito-py` transitive advisories remain.

## 2. Langfuse Server and Worker Image Upgrade (`4.21.0 -> 4.84.0`)

Pinned both `docker-compose.yml` and `docker-compose.production.yml` to Langfuse `4.84.0` (published `2026-11-23T12:22:31Z`, >14 days aged) by multi-architecture (`linux/amd64` + `linux/arm64`) manifest digest:

- `docker.io/langfuse/langfuse:4.84.0@sha256:98dda704ccb87c5704a29eeac4a9de313fcfe9f3d1f01e1df9b8adba31f92d3b`
- `docker.io/langfuse/langfuse-worker:4.84.0@sha256:34c122feaa110afc8b1174d8c9933ec707d670b67e0e58334aaff43d5ce012f6`

### Server 4.22.0–4.84.0 Release Notes, Migrations, and Infrastructure Audit

- **Why `4.84.0` over `4.83.0`:** `4.84.0` is the newest aged (>=14 days) v4 release and includes three fixes directly relevant to our ClickHouse 25.12 and S3/RustFS deployment:
  - `#20521`: gives `scores.metadata` a typed default (migration `0058`) so older pre-`0047` ClickHouse `scores` parts merge cleanly.
  - `#20546`: sets `date_time_input_format = best_effort` on ClickHouse JSON inserts so zoned datetime strings succeed on ClickHouse `< 26.5` (including our pinned `25.12.11.4`).
  - `#20534`: expires idle S3 sockets (`LANGFUSE_S3_SOCKET_IDLE_TIMEOUT_MS`, default `2000`) to avoid `ECONNRESET` during download bursts.
- **ClickHouse / Postgres / Redis / S3 (RustFS) compatibility:**
  - ClickHouse stays pinned on `25.12.11.4` (`docker-compose.yml` and `docker-compose.production.yml`). Upstream bumped its Compose example to ClickHouse `26.3.62.3` in `#19494`, but all ClickHouse migrations `0047`–`0059` and `4.84.0` runtime queries execute cleanly against `25.12.11.4`.
  - 65 Prisma (PostgreSQL) migrations and 13 ClickHouse migrations (`0047`–`0059`, including `scores` metadata default, `audit_logs`, `topics`, `billable_events`) run automatically at startup. Two lightweight background migrations (`encrypt_legacy_webhook_headers`, `backfill_audit_logs_to_clickhouse`) run automatically in `langfuse-worker`.
  - Every `LANGFUSE_*`, `CLICKHOUSE_*`, `REDIS_*`, and `DATABASE_URL` environment variable set in our Compose files was verified present in `v4.84.0` `packages/shared/src/env.ts`, `worker/src/env.ts`, and `web/src/env.mjs` (zero removed or broken env vars).
  - Breaking changes checked (`v4.24.0` `LANGFUSE_AI_PROVIDER`, `v4.31.0` unstable eval endpoints, `v4.38.0` legacy read cutoff for new orgs, `v4.39.0` AI gateway metadata, `v4.71.0` enterprise gov plan): none affect AI Curation tracing, TraceReview v2 observation reads, or our Compose configuration.
  - Worker health endpoint `/api/health?failIfEventPropagationStuck=true` remains intact and reports `stuck: false`.

### Isolated Local Upgrade Rehearsal (`4.21.0 -> 4.84.0`)

Executed in an ephemeral Compose project against ClickHouse `25.12.11.4`, PostgreSQL `16`, Redis `7-alpine`, and RustFS `1.0.7`:

1. Started `langfuse` + `langfuse-worker` at `4.21.0`, sent a trace with SDK `4.18.0` / OTel `1.45.2`, and verified immediate readability via `GET /api/public/v2/observations`.
2. Upgraded `langfuse-worker` and `langfuse` in place to `4.84.0` (ClickHouse kept on `25.12.11.4`).
3. Verified `GET /api/public/health` returned `{"status":"OK","version":"4.84.0"}` and worker `GET /api/health?failIfEventPropagationStuck=true` returned `{"status":"ok","eventPropagation":{...,"stuck":false}}`.
4. Confirmed the pre-upgrade trace remained readable on `4.84.0`, sent a post-upgrade trace with SDK `4.18.0` / OTel `1.45.2`, verified immediate readability on `/api/public/v2/observations`, and confirmed zero errors/fatals in `langfuse` and `langfuse-worker` logs.

## 3. Rebuilt-Image Backend Verification

Verified locally on rebuilt Docker images (`langfuse==4.18.0`, `opentelemetry-api==1.45.2`, `opentelemetry-sdk==1.45.2`, `opentelemetry-exporter-otlp-proto-http==1.45.2`):

- `backend/Dockerfile.prod`: clean multi-stage build, `/opt/venv/bin/python -m pip check` clean, installed SDK/OTel versions verified.
- Focused rebuilt-image `backend-unit-tests` suites (`test_langfuse_client.py`, `test_config.py`, `test_worker.py`, `tests/unit/lib/observability/`, `test_docker_compose_production.py`, `test_package_runner.py`): all passed after updating `test_worker.py` to patch `opentelemetry.exporter.otlp.common.http.time.time` and adding URL-normalization, `LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES`, and Compose digest parity tests.
- `backend-contract-tests`: 892 passed, 5 skipped.
- `scripts/testing/production_compose_contract_test.sh`: passed (verifying default `67108864`, env-file override `33554432`, and host override `0` for both `backend` and `benchmark_worker`).
- `scripts/testing/agent_pr_gate.sh`: 21/21 passed (including `ruff-lint`, `installer-shell-regression-suite`, `publish-artifact-shell-regression-suite`, and `backend-unit-smoke`).
- Full CI backend unit, integration, persistence, and contract suites run on GitHub Actions PR verification prior to merge.

## 4. v0.14.0 Production Maintenance Window Notes

Production Langfuse server/worker image rollout happens only during an explicitly approved maintenance window (separate from merging this PR):

1. Back up dev's Langfuse PostgreSQL database and ClickHouse data volumes, upgrade dev to `4.84.0`, and rehearse both forward operation (a real flow trace verified in Langfuse UI and TraceReview: spans, tool calls, token usage, costs) **and** rollback (stop `4.84.0`, restore the pre-upgrade PostgreSQL and ClickHouse backups, restart `4.21.0`, and verify a historic trace remains readable). Then reapply the `4.84.0` pins on dev and confirm `/api/public/health` reports `4.84.0`, worker health reports `stuck=false`, and a new flow trace loads cleanly before moving to production.
2. Take cold/consistent backups of production Langfuse's PostgreSQL database and ClickHouse data volumes before recreating containers (`docker compose down -v` must never be used).
3. Recreate `langfuse-worker` and `langfuse` onto the pinned `4.84.0` digests while keeping ClickHouse on `25.12.11.4`.
4. Verify `GET /api/public/health` reports `4.84.0`, worker `/api/health?failIfEventPropagationStuck=true` reports `stuck=false`, historic and new traces load in Langfuse UI and TraceReview, and worker logs show no migration or runtime errors.
5. Rollback path if startup migrations fail: stop `langfuse` and `langfuse-worker`, restore the pre-upgrade PostgreSQL and ClickHouse backups, and redeploy the `4.21.0` image digests.
