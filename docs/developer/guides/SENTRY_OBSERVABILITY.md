# Sentry Observability Guide

This guide documents the backend Sentry operating model for AI Curation. It is
for repository contributors adding runtime error reporting, not for storing
secrets or running the self-hosted Sentry stack.

Sentry is the focal point for application error reporting only. CloudWatch and
container logs remain the line-by-line operational record. Langfuse remains the
canonical LLM trace, model-call, tool-call, token/cost, and TraceReview
observability system.

## Configuration

Sentry is disabled unless `SENTRY_DSN` is set.

Configure these values in ignored `.env` files or AWS Secrets Manager, never in
git:

```bash
SENTRY_DSN=
SENTRY_DEV_DSN=
SENTRY_ENVIRONMENT=local
SENTRY_RELEASE=
SENTRY_ALLOW_INSECURE_DSN=false
SENTRY_SYNTHETIC_TEST_ENDPOINTS_ENABLED=false
SENTRY_LOG_EVENT_LEVEL=
SENTRY_TRACES_SAMPLE_RATE=
SENTRY_PROFILES_SAMPLE_RATE=
SENTRY_AI_AGENTS_MONITORING_ENABLED=false
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_OPENAI_INTEGRATION_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_SEND_DEFAULT_PII=false
SENTRY_OPENAI_INCLUDE_PROMPTS=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS=2000
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
RUNTIME_OBSERVABILITY_TAG_VALUE_MAX_CHARS=200
RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS=500
BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS=200
```

Use `SENTRY_RELEASE` for every deployed candidate so events can be tied back to
the exact commit. Leave `SENTRY_TRACES_SAMPLE_RATE` and
`SENTRY_PROFILES_SAMPLE_RATE` **blank** (not `0` or `0.0`) for errors-only mode:
in `sentry-sdk`, omitting `traces_sample_rate` (`None`) disables tracing
completely, whereas `traces_sample_rate=0.0` suppresses newly sampled
transactions but can still continue incoming requests that carry sampled
`sentry-trace` / `baggage` headers. Invalid, non-finite, or out-of-range (`< 0.0` or `> 1.0`) sample-rate strings
also fall back to disabled (`None`). Keep `SENTRY_AI_AGENTS_MONITORING_ENABLED`,
`SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED`, `SENTRY_OPENAI_INTEGRATION_ENABLED`,
and `SENTRY_GEN_AI_STREAM_SPANS_ENABLED` set to `false` unless an installation
explicitly opts into Sentry tracing/AI monitoring (initialization passes
`stream_gen_ai_spans=False` explicitly whenever disabled so SDK defaults do not
stream standalone GenAI spans).

The shared VPN-only release-validation server uses the same errors-only Sentry
policy on the separate development Sentry project so dev validation matches
production behavior. Development Compose accepts the DSN only through
`SENTRY_DEV_DSN`; generic `SENTRY_DSN` shell exports cannot select the dev
backend's project. The standard Make targets also make Compose load backend
settings from the same private `~/.agr_ai_curation/.env` file used for
interpolation:

```bash
SENTRY_DEV_DSN=<development project HTTPS DSN>
SENTRY_ENVIRONMENT=dev
SENTRY_RELEASE=<exact deployed git SHA>
SENTRY_ALLOW_INSECURE_DSN=false
SENTRY_LOG_EVENT_LEVEL=ERROR
SENTRY_TRACES_SAMPLE_RATE=
SENTRY_PROFILES_SAMPLE_RATE=
SENTRY_AI_AGENTS_MONITORING_ENABLED=false
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_OPENAI_INTEGRATION_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_SEND_DEFAULT_PII=false
SENTRY_OPENAI_INCLUDE_PROMPTS=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
```

Use the development project DSN, never the production DSN. For errors-only dev
acceptance, verify:

- controlled caught, uncaught, and promoted-log application failures reach the
  development Sentry project with the deployed `SENTRY_RELEASE`, expected
  `SENTRY_ENVIRONMENT`, redaction, and hashed correlation tags;
- normal requests and requests carrying incoming sampled `sentry-trace` /
  `baggage` headers produce zero Sentry performance transactions, GenAI spans,
  or profiling payloads;
- representative chat and flow runs retain expected Langfuse model/tool
  observations and complete TraceReview export.

Do not generate synthetic errors in production; keep deliberate validation
errors on the development Sentry project. Keep synthetic endpoints disabled
except during a bounded dev ingestion smoke, and return them to `404` afterward.

### Errors-Only Runtime Coverage, Monitoring, Rollout, and Rollback

All AI Curation runtimes share the errors-only Sentry model while keeping the
underlying platform configurable for other installations:

- `backend` (FastAPI API, `docker-compose.yml` / `docker-compose.production.yml`):
  initialized via `initialize_sentry_if_configured()`; defaults to blank
  `SENTRY_TRACES_SAMPLE_RATE` / `SENTRY_PROFILES_SAMPLE_RATE` and `false` AI
  monitoring flags.
- `benchmark_worker` (`backend/src/lib/benchmarks/worker.py`): inherits the
  backend's explicit `SENTRY_*` settings via Compose (skipped when benchmark
  execution gates are disabled).
- Standalone Weaviate CLI (`backend/src/lib/weaviate_client/cli.py`): calls
  `initialize_sentry_if_configured()` with the same backend `SENTRY_*`
  environment variables.
- Durable benchmark resolver API and worker (private ops materialization):
  sets `SENTRY_DSN`, `SENTRY_ENVIRONMENT`, and `SENTRY_RELEASE` without
  enabling tracing, profiling, or AI monitoring flags (errors-only).
- `trace_review_backend` (`trace_review/backend/src/observability.py`): uses an
  isolated errors-only `sentry_sdk.Client` with its own
  `TRACE_REVIEW_SENTRY_DSN`, `default_integrations=False`, and
  `auto_enabling_integrations=False`.

Monitoring and diagnostic tooling (including private trace-review evidence
helpers and release post-deploy checks) must treat intentional errors-only
operation as healthy:

- absence of Sentry transactions, GenAI spans, or profiles is expected when
  `SENTRY_TRACES_SAMPLE_RATE` is blank and `SENTRY_AI_AGENTS_MONITORING_ENABLED`
  is `false`, and must not be labelled degraded;
- zero recent Sentry error events alone does not indicate broken error
  ingestion;
- missing `SENTRY_DSN`, unexpected `SENTRY_ENVIRONMENT` or blank
  `SENTRY_RELEASE`, Sentry access/auth errors, error-ingestion failures, and
  Langfuse/TraceReview retrieval failures must remain visible.

Production rollout steps (coordinator-owned private deployment settings; keep
all DSNs and credentials in ignored private `.env` files or AWS Secrets Manager):

1. Confirm no Sentry metric alerts or saved dashboards depend on performance
   transactions before switching configuration.
2. Set the non-secret production errors-only values (keeping existing
   `SENTRY_DSN`, `SENTRY_ENVIRONMENT=production`, `SENTRY_RELEASE`, and
   `SENTRY_LOG_EVENT_LEVEL=ERROR` unchanged):
   ```bash
   SENTRY_TRACES_SAMPLE_RATE=
   SENTRY_PROFILES_SAMPLE_RATE=
   SENTRY_AI_AGENTS_MONITORING_ENABLED=false
   SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
   SENTRY_OPENAI_INTEGRATION_ENABLED=false
   SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
   ```
3. Deploy through the standard release workflow and verify naturally occurring
   error reporting (no synthetic production events) plus Langfuse/TraceReview
   trace completeness and absence of new Sentry transactions/spans.

Secret-free rollback configuration (only if sampled Sentry tracing and manual AI
spans must be temporarily restored):

```bash
SENTRY_TRACES_SAMPLE_RATE=0.1
SENTRY_PROFILES_SAMPLE_RATE=
SENTRY_AI_AGENTS_MONITORING_ENABLED=true
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_OPENAI_INTEGRATION_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
```

`SENTRY_LOG_EVENT_LEVEL` controls whether ordinary backend Python logs create
Sentry error events. Blank keeps logs as breadcrumbs only. `WARNING`, `ERROR`,
and `CRITICAL` are supported; start production at `ERROR` after a sanitized dev
smoke. Promoted events discard the log message and arguments, retain safe
logger/level/code-location metadata, synthesize a title from those safe fields,
and group by the originating log statement. This captures otherwise-unreported
error logs without storing curator or document content. Explicit
exception-reporting helpers mark their companion log record so the promoted-log
path does not create a duplicate event.

The Agents SDK can capture a review outcome before the application owner
classifies it. While a trusted review owner is live, `before_send` defers the
SDK's `openai_agents` error captures to that owner. Ordinary review stops create
no error event; genuine failures use the sanitized application reporter.
Provider timeouts retain SDK reporting because existing review outcome
classification treats all timeouts as expiry; only a timeout marked by the
review's own deadline is suppressed. This change does not revise that outcome
classification.
Other mechanisms, unowned SDK failures and captures from child contexts after
the owner exits remain reportable. Discarded child-task failures are reported
during drain; transparent SDK `UserError` wrappers retain reporting identity.
This does not alter admission, decisions, Langfuse evidence or span status.

Extraction fan-out propagates the first writer error when its rerun fails. If
the terminal rerun raises a distinct exception, fan-out reports it under
`extraction_fanout_writer_rerun_failure`. During task draining it reports
additional discarded writer failures, including cleanup failures during parent
cancellation, under `extraction_fanout_additional_writer_failure`. Both events
use a fixed message and the discarded exception's class and omit request data.
Cancelled writers and errors already marked as captured stay quiet.

Expected successful liveness, readiness, PDF-extraction-health, document-status,
and batch-status polling transactions are dropped after completion. A failed
transaction on the same route is retained. This keeps operational polling from
dominating the transaction store without hiding provider, readiness, document,
or batch failures.

Chat and flow requests attach stable hashed application identifiers
(`ai_curation.chat.session_id_hash`, `ai_curation.document.id_hash`,
`ai_curation.flow.id_hash`, `ai_curation.flow.run_id_hash`,
`ai_curation.trace.id_hash`) as top-level Sentry tags on the per-request
isolation scope (and on any active transaction when tracing is enabled). This
keeps caught, uncaught, and promoted-log error events correlatable to Langfuse
and TraceReview runs independently of active performance spans, without storing
raw identifiers in Sentry.

Use separate Sentry projects/DSNs for dev and production. `SENTRY_ENVIRONMENT`
is still required, but it is a label/filter, not the isolation boundary.
Current backend routing uses:

- dev: `ai-curation-backend-dev`;
- production: `ai-curation-backend-prod`.

The runtime secret `ai-curation/sentry/runtime` stores the project metadata.
Application hosts (dev, production backend, TraceReview, and durable benchmark
resolvers) should use the HTTPS DSN field (`dsn_https`, targeting
`https://sentry.alliancegenome.org/<project_id>`) for their environment with
`SENTRY_ALLOW_INSECURE_DSN=false`; do not point dev at the production DSN or
production at the dev DSN.

If `SENTRY_ENVIRONMENT` is blank, backend setup falls back to `APP_ENV`, then
`ENVIRONMENT`, then `local`. If `SENTRY_RELEASE` is blank, setup falls back to
`GIT_SHA`.

`http://` DSNs are rejected unless `SENTRY_ALLOW_INSECURE_DSN=true`. Leave
`SENTRY_ALLOW_INSECURE_DSN=false` (the default) in production and dev; use
`true` only for tightly scoped local or private-transport smoke testing when
TLS is unavailable.

`RUNTIME_OBSERVABILITY_TAG_VALUE_MAX_CHARS` and
`RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS` apply to
`report_runtime_exception()`. `BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS`
bounds string tag and context values sent by background-task failure reporting.
Tool/runtime failures and Workshop developer reports use Sentry only. The former
`TOOL_FAILURE_ALERTS_ENABLED` and `TOOL_FAILURE_ALERT_SUMMARY_MAX_CHARS` settings
are retired and ignored; no SNS fallback is used. Prompt suggestions and other
non-error SNS workflows are unchanged. Raw tool error/context text and curator
identity are not forwarded by the tool-failure facade.

Model-facing payload size and delivery failures report through
`observability/payload_contracts.py::report_payload_contract_violation`
(categories `provider_request_blocked`, `output_delivery_failure`, `contract_serialization_failure`), grouped by
category and component. Once an exception is captured it is marked, and
`before_send` drops later events that re-report it through `raise ... from`,
`exc_info`, or a log-message argument, so wrappers and retries do not add
duplicates. See `MODEL_REQUEST_MEASUREMENT_MATRIX.md` for the per-request
model input measurement and the OpenAI `instructions` limit.

`report_tool_failure` reports `sentry_capture_queued`, not notification delivery.
A returned SDK event ID proves only local capture acceptance, not ingestion,
alert-rule execution, or inbox receipt. Before release, verify those stages
separately in the intended project/environment with the operator's approved
controlled test. A high-priority-only rule is not proof that all actionable
tool failures trigger email. Expected user Stop and routine validation outcomes
must not become error alerts.

## Optional AI Agents Monitoring (Opt-In)

Langfuse is the canonical LLM trace, token-analysis, prompt/tool debugging, and
TraceReview backend. AI Curation's default production and release-validation
configuration runs Sentry in errors-only mode (`SENTRY_TRACES_SAMPLE_RATE=`
blank, `SENTRY_PROFILES_SAMPLE_RATE=` blank,
`SENTRY_AI_AGENTS_MONITORING_ENABLED=false`). Sentry AI Agents Monitoring
remains available as an opt-in platform capability for installations or explicit
debugging trials that want Sentry agent latency/tool spans alongside Langfuse;
it must not replace Langfuse observations or TraceReview evidence.

All AI monitoring flags are disabled by default:

```bash
SENTRY_AI_AGENTS_MONITORING_ENABLED=false
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_OPENAI_INTEGRATION_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_SEND_DEFAULT_PII=false
SENTRY_OPENAI_INCLUDE_PROMPTS=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS=2000
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
```

If an installation or dev trial explicitly opts into Sentry AI spans, start with
manual AI Curation spans:

```bash
SENTRY_AI_AGENTS_MONITORING_ENABLED=true
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_TRACES_SAMPLE_RATE=1.0
```

Chat and agent runs bind Sentry Conversations with
`sentry_sdk.ai.set_conversation_id(...)` through
`gen_ai_conversation_scope()`. The value is a stable hash of the AI Curation
chat `session_id`, so Sentry can group related `gen_ai.*` spans without storing
the raw session identifier. Keep this backend-only; do not copy Sentry's
browser/OpenAI examples into frontend code or expose OpenAI API keys in the
browser.

The backend explicitly disables both OpenAI integrations at startup when
`SENTRY_AI_AGENTS_MONITORING_ENABLED=false`, even with the OpenAI libraries
installed. With monitoring enabled, each integration has an independent opt-in.
`SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=true` wraps agent and tool execution.
`SENTRY_OPENAI_INTEGRATION_ENABLED=true` wraps lower-level OpenAI SDK calls.
Both switches default to `false`, which excludes the corresponding integration
from Sentry's automatic setup. After changing these settings, use your deployment's
Compose launch procedure to recreate the `backend` and `benchmark_worker`
containers with the updated environment. Verify in a dev smoke that any enabled
integration supplies the needed spans and works alongside Langfuse OpenInference
tracing.

Keep `SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false` for self-hosted Sentry unless a
dev smoke proves standalone streamed GenAI spans are supported by that instance.
Sentry's SDK docs note that self-hosted instances may need streamed GenAI spans
disabled so `gen_ai.*` spans are sent as part of the transaction. In the
2026-06-29 dev trial, enabling it caused standalone span/EAP items to be
accepted at the HTTP envelope layer but dropped internally.

AI content capture uses `SENTRY_AI_CONTENT_CAPTURE_TIER`:

- `0`: metadata only.
- `1`: reduced bounded/redacted previews, capped by
  `SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS`.
- `2`: internal-heavy prompt/tool/output capture for development debugging,
  capped by `SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS`.

Tier 2 is the default for internal AI Curation Sentry agent monitoring so the
Sentry UI is useful during development and production debugging. The redactor still mechanically scrubs
credential-like keys and values such as auth headers, cookies, tokens, API
keys, DSNs, and bearer/basic credentials. Tier 1 exists as a smaller
reduced-capture rollback mode and defaults to `2000` characters per individual
content string. Tier 2 defaults to `2000` characters per individual content
string or whole nested preview. This default comes from dev smoke evidence: the
larger 20000-character cap made long chat transactions vulnerable to
`too_large:event` drops on self-hosted Sentry.

`SENTRY_TRANSACTION_RETAINED_SPANS_MAX` bounds the number of child spans kept on
one transaction after redaction. When a busy stream-chat run exceeds the cap,
the redactor keeps GenAI spans and errored spans before lower-value HTTP, DB, or
subprocess spans, then records retained/dropped span counts in transaction trace
data. Langfuse remains the full trace source when Sentry receives a compacted
transaction. The default is `50`, which is the cap that allowed a 390-second
dev `/api/chat/stream` run with 50 GenAI spans to survive self-hosted Sentry
ingest after a 300-span cap still produced `too_large:event`.

`SENTRY_OPENAI_INCLUDE_PROMPTS=true` remains a separate compatibility flag for
upstream Sentry/OpenAI integration fields such as `gen_ai.request.messages` and
`gen_ai.response.text`. Tier 2 does not enable those upstream SDK fields by
itself; prefer the tier setting for AI Curation manual `ai_curation.*` spans.
With upstream prompt capture disabled, the transaction redactor still preserves
low-risk metadata such as agent name, workflow, model name, tool name,
operation name, streaming state, token counts, and hashed IDs while filtering
upstream prompts, messages, tool input, and tool output.

Before enabling AI monitoring by default, run a real dev paper/query smoke and
verify all of the following:

- the run appears usefully in the Sentry AI Agents UI;
- the same run still has the expected Langfuse trace/model/tool observations;
- TraceReview can load/export/analyze the same Langfuse trace;
- no dev trial data lands in the production Sentry project.

### Bounded Dev Central-Hub Evaluation

Use the dev-only Sentry project to evaluate whether Sentry can become the
primary debugging surface for application and agent failures. This bounded
retest uses the production-recommended log threshold after the initial
`WARNING+` pass proved too noisy:

```bash
SENTRY_LOG_EVENT_LEVEL=ERROR
SENTRY_TRACES_SAMPLE_RATE=1.0
SENTRY_PROFILES_SAMPLE_RATE=1.0
SENTRY_AI_AGENTS_MONITORING_ENABLED=true
SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=false
SENTRY_OPENAI_INTEGRATION_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_SEND_DEFAULT_PII=false
SENTRY_OPENAI_INCLUDE_PROMPTS=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
```

Run the evidence pass with the reviewed manual AI Curation spans. Keep the
optional OpenAI integrations disabled unless the manual spans leave a specific
evidence gap; the current spans already cover agent, model, tool, validation,
finalization, token, cost, and timing data. Do not enable standalone streamed
GenAI spans: the self-hosted trial dropped those items internally.

The error redactor drops one exact third-party cleanup signature observed after
successful chats: a handled `asyncio` logging `RuntimeError` whose complete
12-frame stack runs from `httpx._client.aclose` through the HTTPX/httpcore/AnyIO
cleanup path to `asyncio.base_events._check_closed`, with every frame outside
the application. Any different mechanism, stack, or event with an application
frame is retained.

The comparison corpus should include a health request, an ordinary API
request, simple chat, document-grounded chat, a curation flow, a handled 5xx,
an unhandled exception, a promoted warning/error log, and a tool or background
failure. For each case, record whether Sentry provides:

- one correctly named request transaction without duplicate framework events;
- ordered agent, model, and tool spans with useful timing and status;
- the release plus safe component, operation, model, tool, and hashed
  correlation metadata;
- bounded Tier-2 debugging context without credentials or unbounded curator or
  document content;
- a useful error issue linked to the surrounding transaction;
- an ingest result rather than `too_large:event` or another relay/store drop.

### Caught failures and correlation

When a stream stops, the runtime drains the SDK run before closing the provider.
A WebSocket close caused by cancellation of an active run produces only a DEBUG
log. If the WebSocket had already failed when the consumer stopped, the reader
explicitly reports `undelivered_websocket_failure` under `sdk_stream`. The
event uses a fixed message and omits the provider close reason and request
metadata. The companion ERROR log skips Sentry promotion. Teardown continues
even if reporting fails.

PDF upload/conversion exception handlers own their explicit background-task
capture. Their diagnostic ERROR logs use `extra={"sentry_skip_event": True}`
so logging integration keeps breadcrumbs without promoting a second event.
Unrelated errors without an explicit capture owner remain eligible for logging
capture; there is no global trace/message deduplication cache.

During upload figure-locator classification, the local PDF orchestrator reports
`process_pdf_document_failed`. The provider Markdown worker reports
`pdf_jobs.execute_provider_markdown` with the `provider_markdown` failure stage.
Both events carry the upload trace, hashed document ID and exception details.
While either upload owns the classifier failure, SDK errors and overload retry
diagnostics reach local logs and the worker's terminal report carries the
exception to Sentry. If the PDF orchestrator's explicit capture fails, its tracker
error log remains eligible for promotion. Standalone classifiers retain their SDK
reporting.

Provider conversion starts Markdown ingestion only after the selected artifact
is committed. A selection transaction failure goes through the existing
`provider_conversion` failure stage with a fixed, chain-free exception. The
worker still records the failure if reporting raises. A job already terminal
when locked stops quietly.

The specialist invocation wrapper attaches the actual invoked tool name to
`SpecialistOutputError`. Flow capture follows the typed exception cause/context
chain (with cycle protection), retaining that technical identity and the
`specialist_output_invalid` category. It does not extract metadata from error
messages or publish custom-agent display names. Unknown origins remain unknown.

Ordinary chat recognizes typed OpenAI `bio_policy` refusals through SDK exception
chains using the classifier shared with saved flows. The caught specialist tool
formatter returns a structured `provider_content_policy` outcome with
`retryable=false`; propagated chat failures emit the same safe outcome in
`RUN_ERROR`. These terminal boundaries own the sanitized Sentry report, with
provider/category tags and fixed error-code/retryability context. The specialist
stream and SDK producer logs remain breadcrumbs for this category before terminal
capture, and captured exceptions use
the shared duplicate guard. Aborted extraction staging is retained internally
but is not published as finalized output. Curator guidance identifies the
provider safety check and directs feedback instead of retrying. Saved-flow
messaging and unrelated provider-error handling are unchanged.

Tool-failure notifications use canonical `ai_curation.trace.id_hash` and
`ai_curation.chat.session_id_hash` tags. Final redaction removes raw application
identifier tags, while preserving Sentry's native `contexts.trace` identifiers.
An SDK capture ID still proves queueing only, not ingestion or email delivery.

Compare those results with the matching Langfuse/TraceReview evidence. Do not
retire TraceReview based only on Sentry UI parity: Agent Studio and Prompt
Explorer currently call TraceReview APIs, and TraceReview provides exact
payload retrieval, reconstruction, token/cost analysis, and durable diagnostic
views that Sentry intentionally bounds or redacts. Retirement requires either
replacement Sentry-backed APIs for those consumers or an explicit decision to
remove the affected capabilities.

### Deterministic Curation Prep And Handoff Spans

Not every AI Curation "agent" path is an OpenAI model call. Curation prep and
curation handoff are deterministic orchestration surfaces, but they still need
Sentry timeline coverage because they are where extracted candidates become
curator review sessions.

Use `gen_ai_invoke_agent_span()` for these paths with:

- `gen_ai.provider.name=ai_curation`
- `gen_ai.response.streaming=false`
- deterministic model labels such as `deterministic_programmatic_mapper_v1`
  and `deterministic_curation_handoff_v1`
- `ai_curation.agent.source=deterministic`
- hashed conversation, document, trace, and flow identifiers
- bounded status/count fields such as prep review-row count, envelope-ref
  count, handoff adapter count, and handoff review-session count.

Current dev proof from release `e455936c`:

- `/api/curation-workspace/prep` event
  `a3c36013-3ac2-491c-9088-e4c8e8fa1b4b` stored a `Curation Prep`
  `gen_ai.invoke_agent` span with `ai_curation.workflow=curation_prep_chat`,
  source kind `chat`, status `success`, and one review row.
- `/api/chat/execute-flow` event
  `8771c351-d44f-4fc4-ad59-1044f066afab` stored both `Curation Handoff` and
  nested `Curation Prep` spans with `ai_curation.workflow=curation_handoff`,
  status `success`, one adapter, and one review session.

The matching Langfuse/TraceReview traces were
`69f0431d79d61dfceb5ec15bfc139e46` for chat prep and
`0a87824c70af0c741181a10158c093e3` for flow handoff; both loaded in
TraceReview with no trace errors.

## Initialization

Backend initialization lives in `backend/src/lib/observability/sentry.py`. The
API calls it during app startup. The standalone Weaviate CLI calls it before
connecting to Weaviate, and the benchmark worker calls it as its first runtime
initialization step when both execution gates are enabled. Disabled workers
skip Sentry and all other runtime initialization. With a configured DSN,
the API refuses to start if DSN validation, SDK import, or core SDK setup fails.
The startup error omits configuration values and the underlying exception.
Optional AI integration loading remains warn-only. The standalone worker and CLI
log a warning and continue if Sentry initialization fails. All three processes
use the SDK's default atexit integration to flush pending Sentry events on exit.
The worker also flushes Langfuse after claim tasks stop.
The CLI owns the startup error log for connection and engine-version failures.
It logs a fixed message and the exception class so log promotion produces one
event without connection details.
Application error and transaction events omit the SDK's `extra["sys.argv"]`
field because command arguments can contain API keys and raw identifiers.

Configured Langfuse failures report under component `langfuse` and group by
operation (`initialization_failed`, `instrumentation_failed`,
`authentication_failed`, `export_failed`, or `flush_failed`). A configured initialization that
returns no client reports once at the client boundary. Authentication and
instrumentation failures retain the client for best-effort tracing. Reports
carry the exception class when available. The OTLP exporter reports a terminal
batch failure even when the public flush returns normally. Application companion
warnings, SDK authentication logs and this exporter's OTLP logs skip event promotion.
Workers continue claiming work even when tracing or reporting is unavailable.

The worker uses the same Sentry configuration as its backend counterpart:
development overrides `SENTRY_DSN` with `SENTRY_DEV_DSN` and reads release,
environment and other settings from the shared dev env file; production passes
the backend's explicit Sentry settings, including production DSN, release and
environment. Production benchmark execution gates remain disabled.

The SDK setup:

- uses `before_send` and `before_send_transaction` to redact event payloads;
- sets `send_default_pii=False`;
- drops local stack-frame variables with `include_local_variables=False`;
- disables HTTP request-body capture with `max_request_body_size="never"` so
  Starlette/FastAPI wrappers do not buffer or parse multipart uploads before
  endpoint checks run;
- keeps logs as breadcrumbs by default and promotes the configured
  `SENTRY_LOG_EVENT_LEVEL` threshold to redacted, safely grouped events;
- disables Starlette/FastAPI handled-status auto-capture so explicit handled
  5xx reports do not duplicate framework events.

Unhandled backend exceptions are handled by the Sentry framework integrations.
Handled failures must report explicitly through one of the facades below.

## What Sentry May Contain

Allowed low-risk context:

- component and operation names;
- HTTP status code and log level;
- logger name;
- bounded counts, booleans, and stage names;
- operational trace IDs when they are needed for debugging;
- hashed identifiers for documents, sessions, runs, jobs, turns, flows, and
  batches.

Outside the explicit AI-agent content tier controls, never send raw curator or
document content:

- prompts, messages, transcripts, raw text, chunks, abstracts, PDF content, or
  verified quotes;
- API keys, DSNs, cookies, auth headers, tokens, passwords, private keys, or
  credentials;
- raw SQLAlchemy exceptions when their statement or params may contain prompt,
  custom-agent, flow-definition, feedback, or document text.

The AI Curation manual `ai_curation.*` span fields are the reviewed exception:
`SENTRY_AI_CONTENT_CAPTURE_TIER=2` intentionally keeps rich internal
prompt/tool/output context for debugging after mechanical credential scrubbing
and bounded truncation. This exception does not enable upstream
Sentry/OpenAI `gen_ai.*` prompt fields; those remain controlled by
`SENTRY_OPENAI_INCLUDE_PROMPTS`.

`contexts.error_detail` is the second reviewed exception, added in v0.9.18 for
KANBAN-1771. It publishes the structured detail our own error types already
carry: `issues` (field path, reason, expected, actual kind, message) from the
conformance and integrity errors, and `details` from `SpecialistOutputError`,
which includes the underlying database error on a persistence failure.

Chris's decision, 2026-09-18: this Sentry is self-hosted in the same compose
stack, these payloads are published literature and extraction output rather
than personal data, and over-scrubbing them repeatedly cost more than it
protected. A curator's flow failed on 2026-09-18 and the exact offending field
had to be traced by hand because the alert said only "Record does not conform
to its saved output structure".

That context is attached after `_redact_event` and applies its own redaction
policy. Content capture remains enabled by default. Setting
`SENTRY_CONTENT_REDACTION_ENABLED=true` filters string values in `issues`,
`details`, and `unknown_fields`, including nested persistence exception text
and diagnostics from chained exceptions. Exception types, cause types, error
codes, and numeric omission counts remain available for classification.

Two limits apply regardless of the content-redaction setting:

- credential-shaped **values** are still redacted with `_SECRET_PATTERNS`,
  because a DSN or bearer token can sit inside an ordinary-looking string such
  as a SQLAlchemy connection error;
- `SENTRY_STRUCTURED_ERROR_MAX_ENTRIES` caps each diagnostic list at 200 entries
  by default, and `SENTRY_STRUCTURED_ERROR_MAX_CHARS` caps the context at 60,000
  characters by default. The context trims its entries rather than dropping the
  context, because Sentry discards an over-large event outright and that would
  lose the alert entirely. Tune these settings for diagnostic depth and ingest
  size; both are documented with `SENTRY_CONTENT_REDACTION_ENABLED` under
  operational limits in `.env.example`.

Only our own error types qualify. That allowlist is noise control, not a
privacy boundary: without it, any third-party exception exposing `.code` or
`.details` would tag most events with a meaningless context.

Global redaction filters sensitive keys, content-like keys, common secret
patterns, request query strings, cookies, request bodies, exception values,
breadcrumbs, arbitrary extra data, and stack-frame locals. The reviewed
exceptions above use their respective content policies; structured exception
details honor the global content-redaction switch.

The shared logging/Sentry credential redactor requires a word boundary before
`sk-` and `pk-` API keys so task IDs and words such as `risk-assessment` survive.
Authorization-header Basic/Bearer values are scrubbed regardless of shape.
Outside headers, Basic must decode as base64 containing the `user:password`
separator; Bearer must contain at least 16 token characters with a non-letter
or mixed case (excluding title case). Basic uses its own base64 alphabet;
trailing sentence periods do not count toward Bearer length or shape, while
internal JWT separators remain supported. These shape checks preserve ordinary
phrases such as "Basic phenotype" and "Bearer of the mutation". Arbitrary
opaque values indistinguishable from prose still require sensitive structured
keys or request-local `active_secret_redaction` coverage.

## Reporting Facades

Use `raise_sanitized_http_exception()` for caught endpoint failures that become
client-safe HTTP errors:

```python
raise_sanitized_http_exception(
    logger,
    status_code=500,
    detail="Failed to update resource",
    log_message="Unexpected database error updating resource",
    exc=sanitized_exc,
)
```

Rules:

- report only server-side failures; 4xx validation/auth conflicts generally
  should not report;
- keep public `detail` stable and client-safe;
- pass a sanitized wrapper exception if the original exception may include
  curator text, SQL params, prompts, flow definitions, or feedback;
- ensure sanitized wrappers do not retain raw exception chains when the original
  exception is sensitive.

Use `report_runtime_exception()` for caught non-HTTP runtime failures:

```python
report_runtime_exception(
    exc,
    component="flow_executor",
    operation="extraction_persistence_failed",
    context={"chunk_count": chunk_count, "flow_run_id": flow_run_id},
)
```

PDF job stream snapshots retain their shielded worker after stream cancellation.
The worker still closes its own SQL session; an abandoned failure reports once
with component `pdf_jobs` and operation `abandoned_snapshot_failed`. The report
uses a fixed, chain-free exception with no SQL, DTO content, or identifiers.
Successful abandoned snapshots and cancellation remain quiet. Live failures
propagate to the existing request failure owner without explicit capture here.
Reporting failures cannot escape the completion callback; its fixed warning
skips Sentry log promotion.

While an import runs, a failed heartbeat write for its queued PDF jobs reports
`queued_job_heartbeat_failed` under component `pdf_jobs`. The event contains a
fixed, chain-free error and the bounded exception class. It omits request data,
SQL, parameters, and job IDs. The keeper retries at the configured poll interval
even if reporting fails. It reports once per outage, and a successful write
enables a new report on the next failure. Companion warnings skip log promotion.
Ordinary keeper cancellation is quiet.

If concurrent identifier preparation fails for several papers, the request
handler owns the error that reaches it. Each additional distinct server failure
reports `source_import_peer_preparation_failed` under `identifier_import`,
with a fixed, chain-free exception and only the exception class as context.
Cancellation, request validation and previously captured failures stay quiet.

Upload execution reports secondary reconciliation and provider cleanup failures
under component `pdf_jobs`. Each failed operation emits a separate event.

| Operation | When it is reported |
| --- | --- |
| `provider_markdown_sql_reconciliation_failed` | Recording the failed main file or paper in SQL raises during a Markdown import. |
| `provider_conversion_sql_reconciliation_failed` | Recording the failed main file or paper in SQL raises during a conversion import. |
| `upload_index_status_reconciliation_failed` | Writing the failed processing status to Weaviate raises or returns an unsuccessful result during import, local upload, or cancellation. |
| `provider_markdown_close_failed` | Closing the Markdown import's provider raises. |
| `provider_conversion_close_failed` | Closing the conversion import's provider raises. |
| `supplement_stage_provider_close_failed` | Closing the supplement worker's provider raises. |
| `supplement_stage_terminal_write_failed` | Marking the supplement job failed raises after its worker fails to launch. |

Each event uses a fixed, chain-free error and omits the HTTP request, raw
identifiers, exception text, and write-result details. A raised error contributes
only its bounded exception class. A rejected Weaviate write contributes the
fixed context value `failure_kind=write_rejected`. The caller owns reporting
from the first Weaviate connection attempt through the status write. Companion
warnings skip Sentry log promotion. A cleanup or
reporting failure preserves the original job or stage outcome, including cancellation.

The PDF viewer reports missing ready artifacts after verifying ownership,
display mode, and ready status. Under component `pdf_viewer`, a missing ready
PDF on either the per-file `/content` route or the document `/content` route
produces `pdf_viewer_ready_file_bytes_missing`. An absent processed-elements
path or file produces `pdf_viewer_ready_file_elements_missing`. Both return
404. Unsupported stored elements or section maps produce
`pdf_viewer_stored_display_data_invalid` and return 500. Only this last event
has an underlying exception class to record. All three use fixed, chain-free
errors and omit paths, identifiers, and stored content. These reports drop
the SDK's HTTP request metadata because the URL contains document and/or file
identifiers. Companion warnings skip log promotion. Ordinary file lookup and
non-ready files stay quiet, and the document `/content` route keeps serving
existing non-ready main PDFs without reporting missing bytes for them. The
per-file attachment route uses the same reporting policy for a missing ready
PDF or converted Markdown artifact, with operation
`paper_download_artifact_missing` and HTTP 404. The Documents dialog's
`/download-info` and `/download/{file_type}` routes use this operation when
a ready local main file loses its PDF, a text main file loses its source
Markdown, or a ready local PDF loses Markdown recorded on its file row.
The availability check marks the artifact unavailable and the download returns
404, including when Sentry delivery fails. Optional PDFX and processed JSON
downloads stay quiet.

Canonical agent history reports failed writes, searches, reads and integrity
checks with component `agent_history` and operations `write_failed`,
`search_failed` or `read_failed`. Reports use fixed, chain-free exceptions and
only the original exception class; SQL, prompts and stored payloads are omitted.
Companion logs skip Sentry event promotion. A write failure disables context
eviction and reports once per invocation, including concurrent failures, without
retrying a completed tool mutation. Expected missing/out-of-scope events and
invalid paths or cursors remain quiet. Reporting failures cannot interrupt work.

Hierarchy resolution reports caught setup and provider failures with component
`hierarchy_resolution` and operation `resolve_hierarchy`. The report contains a
fixed, chain-free error and the original exception class, without provider text
or document content. Already captured section-index contract failures are not
reported again. The companion error log skips event promotion, and flat-document
results remain unchanged if reporting is unavailable.

Benchmark document conversion reports extraction configuration errors and PDFX
errors carrying provider-boundary failure metadata with component
`benchmark_document_conversion` and operations `document_conversion_configuration`
and `document_conversion_extraction`. Reports retain only the operation and
exception class through the sanitized benchmark wrapper; provider details and
exception chains are omitted. Unmarked invalid-input/empty-document parsing
errors and cancellation remain quiet. Terminal `extraction_failed` results are
preserved even when capture fails, and companion warnings skip event promotion.

If an accepted benchmark PDF cannot be read or its SHA-256 digest has changed,
`benchmark_document_conversion` reports `document_conversion_read_uploaded_pdf`.
The `runtime_exception.type` field distinguishes `read_failed` from
`digest_mismatch`. Events omit request data, storage paths, blob references,
digests, and PDF content. The job records `source_unavailable` before parsing,
including when reporting fails.

When benchmark document preparation fails, the worker owns the original error.
Preparation attempts the file and paper failure updates independently. Each rejected
update reports under `benchmark_document_preparation` with operation
`reconcile_failed_preparation` and phase `mark_file_failed` or `sync_sql_document_status`.
The request-free report carries the phase and exception class. If reporting raises,
the warning names only the phase and skips Sentry event promotion.

Flow export reports a bundle main cannot build consistently with component
`flow_export` and operation `flow_export_inconsistent`; the curator still sees the
fixed `cannot_run` reason and the rest of the list answers. The benchmark flow import
resolver reports untrusted, invalid and conflicting bundles, and a runnability report
that fails after a committed import, with component `benchmark_flow_import` and the
event name as operation. Both use chain-free wrappers carrying only a fixed check code
or exception class; bundle content, flow names, tokens and signatures are omitted, and
the companion ERROR logs skip event promotion.

Identifier-like runtime context is hashed by the global Sentry hook when it uses
recognized keys such as `artifact_id`, `batch_id`, `document_id`, `episode_id`,
`flow_id`, `flow_run_id`, `job_id`, `run_id`, `session_id`, `trace_id`, or `turn_id`.

Background validation prefetch reports package infrastructure failures under
`validation_prefetch` as `prefetch_worker_failed`. Unexpected closed-profile
resolution failures, including database timeouts, use
`prefetch_profile_resolution_failed`. When a worker succeeds but returns a
lookup classified as `lookup_dependency_failure`, prefetch reports
`prefetch_lookup_dependency_failure` once and skips caching the result.
These reports omit request data and use fixed, chain-free messages. Only an
allowlisted failure code or exception class appears in `runtime_exception.type`.
Lookup budget timeouts, owner changes, ordinary misses and expected policy
denials stay quiet. Failed prefetch work leaves the lookup to the live
validator even if reporting fails.

A required provider map that fails to load or has no usable mappings sets
`lookup_failure_code=lookup_provider_mapping_failed`. A configured database
client that cannot initialize sets `lookup_client_initialization_failed`.
Both keep `lookup_status` and `failure_classification` set to `blocked`.
The catalog reports the code under `tool_result` before paging and marks the
SDK copy with `lookup_failure_handled=true` even if reporting fails. Streaming
reports direct calls that lack this marker. Prefetch reports under
`validation_prefetch` with `prefetch_` before the code and skips caching.
Each invocation reports once without request data, configuration values or raw
exceptions. Stored reads, missing optional database URLs and policy denials
stay quiet.

Database health probes report `lookup_client_initialization_failed` under
`curation_db_health` if a configured client cannot be created or refreshed.
The probe sends one fixed error without request data. The shared client
constructor skips log promotion so each caller owns its report.

When a bulk lookup returns matches alongside a source outage, the package sets
`partial_source_failure=true` on the successful response. The catalog reports
`lookup_partial_source_failure` under `tool_result` before paging. It keeps the
signal visible to Langfuse and TraceReview and marks the SDK copy with
`partial_source_failure_handled=true` so streaming callbacks skip a second
attempt even if delivery failed. Direct provider adapters pass the signal to
the streaming callback for every fresh lookup, including page and detail reads
and rejected cursors. Bulk detail warnings skip log promotion. Single searches
retain their sanitized warnings under the configured log event level.
Background prefetch reports `prefetch_lookup_partial_failure` under
`validation_prefetch` before applying the usual cache rules. Both paths report
once per invocation, omit request data, queries, SQL and provider payloads, and
preserve the successful results if reporting fails. A miss alongside a match
stays quiet. Reading a stored lookup does not repeat the report.

A database outage during validator fast-path authorization triggers one
`validator_fast_path_authorization_failed` warning under `validation_fast_path`.
The report uses a fixed, chain-free error and omits request data, SQL and
identifiers. Dispatch still runs the ordinary validator if reporting fails.
Eligibility and prompt provenance denials stay quiet.

A failed shadow quick check reports once with component `validation_review` and
operation `quick_check_failed`, even when both order requests fail. Provider,
credential and response-format failures use a fixed, chain-free exception with
the first failure's exception type in bounded runtime context. Refusals, missing
answers and cancellation stay quiet. Companion logs skip event promotion, and
the observer keeps its trace diagnostics even if capture fails.

A validation review source that fails envelope validation
(`source_projection_invalid`, v0.11.6) reports one event with component
`validation_review`, operation `source_projection_invalid`, tag `phase` naming the
check (`selection_source`, `published_source` or `published_match`), a fingerprint of
those fixed codes so these stops group as one issue per check, and context with the
stage, hashed `artifact_id` and `episode_id`, plus the sanitized structural
failure diagnostics (`exception_type`, `exception_module`, `origin_file`,
`origin_function`, `origin_line`, and `traceback_frames`). The wrapper is
chain-free and names only the exception class; validation messages and record
content are omitted, and the companion ERROR log, which names the raw
identifiers and the failing reference locations, skips event promotion.

When cancellation interrupts chat or flow validation review, or when a
workspace review operation hits an unexpected operational failure
(`validation_review` / `execute_review_work` or `workspace_review_operation`),
`report_operational_failure` wraps the failure in a chain-free `RuntimeError`
carrying the exception class (plus safe structural `error_code` and
`provider_operation` identifiers when present) and preserves the root
traceback (safe because `include_local_variables` is `False` and `before_send`
strips stack frame variables). Sanitized, secret-scrubbed structural
diagnostics (`exception_type`, `exception_module`, `error_code`,
`provider_operation`, `http_status`, `sqlstate`, `db_error_type`, `errno`,
`origin_file`, `origin_function`, `origin_line`, `cause_types`, and
`traceback_frames`) are merged into runtime context without raw exception
messages, credentials, SQL parameters, or document content, and the companion
ERROR log skips event promotion. Expected review stops stay quiet, and
propagated work errors retain their existing reporting owner.

Chat partial-result recovery reports failures saving access to durable extraction
results after a summary failure with component `chat_stream` and operation
`partial_result_recovery_persistence_failed`. The fixed, chain-free exception
includes only exception-type context; SQL, chat content, and result references
are omitted. The companion error log skips event promotion. Reporting failures
preserve the existing `turn_failed` response, and missing sessions remain quiet.

Saved-result inspection, original and selected flow inspection manifests, and
completed flow extraction persistence each report a sanitized runtime exception.
Their companion warnings use a fixed message and record the caught exception's
class in `error_type`. This keeps exception text and tracebacks out of application
logs. The `sentry_skip_event` flag suppresses duplicate event promotion.

Agent Studio reports unexpected registered diagnostic and flow-tool handler
exceptions with component `agent_studio`, operation `tool_handler_failed`, and
the registered `tool_name` tag. The sanitized exception and companion log retain
only the original exception class name as failure detail. Exception chains are
severed; prompts, tool payloads, and raw provider errors are omitted. The
companion log skips event promotion, and the generic tool failure result is
unchanged when capture is unavailable. Routine validation results and tool-scope
rejections do not report.

Startup validation best-effort deactivation of agents referencing unavailable
tools reports database write failures with component `agent_studio` and
operation `startup_agent_deactivation_failed`, grouped by
`["agent_studio", "startup_agent_deactivation_failed", exception_type]`, and
session-close failures after a committed write under operation
`startup_agent_deactivation_close_failed` at level `warning`.
Reports use fixed, chain-free exceptions, carry only the bounded exception
class (`type`) and `candidate_count` (on write failures) in runtime context so
they survive strict content redaction, and set `include_request=False` so SQL
statements, agent prompts, and raw exceptions are omitted. Companion logs and
`agent_deactivation_failed` finding warnings skip event promotion without raw
exception text or tracebacks, deactivation success logs emit only after
`db.commit()`, the cached startup report counts only confirmed deactivations
and distinguishes unconfirmed/failed writes (`disabled=False`,
`disabled_agent_count`, `deactivation_failed_agent_count`), and capture
failures preserve best-effort startup behavior.

Agent Studio chat reports missing or blank OpenAI credentials through
`raise_sanitized_http_exception()` before invoking the provider. The exception
contains only a fixed configuration-failure message; request content and
credential values are omitted. The HTTP 500 detail remains `Chat service not
properly configured` even when capture fails, and the companion log skips event
promotion.

Agent Studio flow proposals do not persist flows. The final create operation in
`src/api/flows.py` reports unexpected add, commit, and refresh failures through
`raise_sanitized_http_exception()`, which delegates to `report_runtime_exception()`.
Only PostgreSQL unique violations of `uq_user_flow_name_active` are expected name
conflicts and return 409 without capture. Other persistence failures roll back and
return the stable 500 detail even when Sentry capture fails. Reports and companion
logs use a chain-free flow database wrapper containing only the operation and
exception class; raw SQL, flow names, descriptions, and definitions are omitted.

Use `add_observed_background_task()` or `report_background_task_exception()` for
FastAPI background tasks. Background-task identifier tags are hashed before
capture.

Cost attribution lookup and span enrichment failures report with components
`cost_context` and `cost_tracing`, and operations `attribution_lookup_failed`
and `span_enrichment_failed`, respectively. Reports use fixed, chain-free
exceptions and exception-type context bounded by the runtime reporting facade.
Best-effort attribution and span completion survive capture failures. Missing
ownership, omitted provider usage, and cancelled attempts do not report cost
instrumentation failures. Companion warnings skip log-event promotion;
Langfuse remains the source of model usage and cost evidence.

Chat trace files-read metadata attribution reports lookup and Langfuse
span-update failures under component `openai_runner` and operation
`trace_files_read_failed` at level `warning`. Reports use a fixed, chain-free
exception (`Failed to record trace files read metadata`), group by
`["trace_files_read_failed", stage, exception_type]`, include only the bounded
`step` (`lookup` or `span_update`) and `type` (exception class) in runtime
context so both survive strict content redaction, and set
`include_request=False` so request data, filenames, history payloads, and raw
exceptions are omitted. Companion warnings skip log-event promotion without raw
exception text or tracebacks, and reporting failures never fail the curator's
run.

Invalid persisted resolution records report at the shared resolvable-value read
boundary with component `resolvable_values`, operation
`read_invalid_persisted_record`, and category `invalid_persisted_resolution_record`.
Reports contain only structural booleans and a fixed, chain-free exception;
stored values, validation error text, and extracted wording are omitted. Reads
still demote damaged records without changing storage when reporting fails.
Valid historical values and ordinary unresolved outcomes stay quiet. Companion
read and materialization warnings skip log-event promotion to avoid duplicates.

Verified `record_evidence` payloads that fail evidence-summary validation report
at `error` level with component `evidence_summary`, operation
`verified_evidence_dropped`, tags `tool_name=record_evidence` and
`failure_type=invalid_verified_summary_fields`, and fingerprint
`["evidence_summary", "verified_evidence_dropped", source, invalid_fields]`.
Reports are owned by the authoritative `record_evidence` tool-summary runners
(`step=tool_summary`) and primary recorded-evidence registry canonicalization
(`step=recorded_registry`); secondary SSE projection (`report_drops=False`),
secondary/read-only canonicalization passes (`report_recorded_drops=False`), and
generic normalization of persisted or model-written payloads stay quiet so a
single drop is never reported twice or falsely triggered without a tool call.
Reports use a fixed, chain-free exception, carry only the bounded `step` and
structural field booleans/counts in runtime context, set
`include_request=False`, and omit quotes, entity labels, section titles,
arbitrary payload keys, and raw identifiers. Companion error logs skip
log-event promotion (`extra={"sentry_skip_event": True}`), non-verified or
discarded results stay quiet, and reporting failures never interrupt summary
processing.

When a surviving object references evidence that its published snapshot cannot
resolve, chat review reports `published_evidence_unresolved` under
`validation_review` once per affected delivery. A direct review continuation
loads the authorized published projections once and uses the same evidence
for the responder's verified quotes and the streamed evidence summary.
Each later turn or saved replay resolves evidence afresh and reports once
if it still encounters unresolved references.
The only failure details are `missing_count` and `ambiguous_count`. Each
projection checks each surviving ID once, even if another snapshot supplied
that ID for display. Chat displays each resolved ID at most once per delivery.
The fixed, chain-free error omits the request, identifiers and evidence content.
Companion warnings skip log promotion. Chat still omits unresolved evidence if
reporting fails. Retirement, discarded records and secondary normalization
remain quiet.

If a request is cancelled while the transaction marking a file removed is
running, an unexpected transaction failure reports once under `document_files`
with operation and fingerprint `file_removal_mark_failed`. The event uses a
fixed, chain-free message and a `failure_type` tag containing the exception
class. It omits request data and file and document identifiers. Lock conflicts
and business or HTTP refusals stay quiet. The caller receives the original
cancellation even if capture fails.

Unfinished file-removal cleanup steps (`pieces`, `stored_files`, `piece_count`,
`file_row`) that leave `cleanup_finished=False` report at error level with
component `document_files`, operation `file_removal_cleanup_failed`, and
fingerprint `["file_removal_cleanup_failed", step]`; outline-cache invalidation
failures (`cache`, where `cleanup_finished=True`) report at warning level.
Reports wrap failures in a traceback-bearing, chain-free
`FileRemovalCleanupFailed` carrying only the cleanup step and original exception
class name, hash `document_id` through runtime context redaction, omit HTTP
request metadata (`include_request=False`) so raw document and file URLs are not
sent, and mark companion logs with `extra={"sentry_skip_event": True}` to avoid
duplicate promoted-log events. Capture failures leave the removal HTTP response
(`removed`, `cleanup_finished`, `ready_file_count`) unchanged.

Use the tool-failure notifier only for tool/specialist failure alerts. Do not
use it as a generic application-error facade. Its Sentry events correlate through
`ai_curation.trace.id_hash` and `ai_curation.chat.session_id_hash`, using the
shared identifier hash function. Tool, source, and error classification remain
tags; raw application trace/session/curator IDs are omitted from custom Sentry
payloads. Sentry SDK tracing identifiers and the separate SNS payload are unchanged.

A startup batch recovery worker that exits with an uncaught exception, including
a failed initial lease claim, reports one `batch` / `startup_batch_recovery_worker`
event. The event contains a fixed message and the exception class. It omits
request data, batch IDs, SQL and exception text. The companion error log and
any warning about a reporting failure skip Sentry log promotion. The callback
discards every completed task, even if reporting fails. Successful and cancelled
tasks stay quiet.

When a batch worker reaches its local lease deadline without a confirmed renewal,
it fences active papers and reports one `batch` / `renew_batch_lease` event with
`failure_category=local_lease_expired`. A rejected heartbeat or a document
checkpoint that detects expiry while the worker still owns the lease triggers
the same alert, even if the local timer has yet to run. The event omits request data, batch
identifiers and database error details. Retry warnings stay in the logs.
User cancellation and confirmed ownership transfer do not emit this alert.

If graceful shutdown raises an exception while releasing a batch lease, the
worker reports one `batch` / `release_batch_lease_on_shutdown` event with a
fixed error message. It omits request data, identifiers and database error
details. The shutdown warning records that the lease is retained until expiry.
A release rejected because ownership has changed stays quiet.

If saving a batch handoff outcome fails, the handler attempts one
`batch` / `curation_handoff_outcome_persist_failed` report after rollback.
The event includes the hashed batch ID and omits the batch-document ID,
request data and database error details. A reporting failure leaves the
original handoff result unchanged. Both warnings skip Sentry log promotion.

If the database fails during a batch output file ownership check, the worker
withholds the file and reports `batch` / `validate_file_ownership`. The event
contains a fixed message and the exception class in `failure_type`. It omits
request data, SQL, file paths and identifiers. The check also withholds files
with missing or mismatched ownership records without reporting a database failure.

Batch ZIP downloads report recoverable member write/compression failures with
component `batch_zip` and operation `entry_write_failed`. A failed construction
whose requesting coroutine was cancelled reports `abandoned_build_failed` when
the worker completes. Both use a fixed, chain-free exception without file paths,
filenames, owner IDs, SQL, or raw exception text. Ordinary missing/ineligible files
and expected 400/404 results stay quiet. Construction failures still awaited by
the request propagate to framework capture rather than being reported twice.
These downloads do not change Langfuse or TraceReview instrumentation.

Preferred-flow setup (lookup and stream construction) marks propagated exceptions
without changing their type or response classification. When chat streaming handles
these failures, it reports component `preferred_flow_chat_stream`, operation
`setup_failed`, with a fixed, chain-free wrapper and only exception-type context
bounded by the runtime facade. SQL, identifiers, and curator content are excluded.
The companion log omits the raw exception/traceback and skips event promotion.
Reporting failure preserves terminal notice persistence and replay. Structured
flow-runtime failures retain their existing capture owner; non-stream chat retains
its HTTP reporting owner. Langfuse and TraceReview contracts are unchanged.

Reference lookup reports configured development-reader authentication failures with
component `document_reference`, operation `development_reader_authentication_failed`,
and failure category `development_reader_unavailable`.
The event uses a fixed, chain-free message and only the exception class as context.
The curator receives `token_unavailable` even if reporting fails. A missing
curator token or a provider-rejected curator login returns `token_unavailable`
with sign-in guidance and produces no lookup event. If the provider rejects a
configured service reader, the lookup returns `source_unavailable` and reports
an error under `reference_lookup_service_bearer_rejected`.

Under the same `document_reference` component, other provider lookup failures report
as errors with operation `find_document_reference`. Provider cleanup failures
report as warnings with operation `provider_cleanup_failed`. Both use fixed,
chain-free exceptions and the runtime facade bounds the exception class in
context. Companion warnings skip log-event promotion. Cleanup and reporting
failures preserve the lookup result. Not-found and access-denied outcomes
produce no lookup event. All reference failure events omit the framework
request because its URL can contain a private document or session UUID.

Both file-listing routes report unexpected provider-acquisition and listing
errors under component `document_file_listing` and operation
`file_listing_failed`. They return the same HTTP 500 error code even if
reporting fails. An expired curator bearer
returns HTTP 409 `document_source_curator_token_unavailable` without emitting a
Sentry event, while a rejected service-reader bearer reports once under
`document_file_listing` and operation `file_listing_service_bearer_rejected` and
returns HTTP 503 `document_source_curator_token_unavailable` even if reporting
fails. Provider close failures report
as warnings under `provider_cleanup_failed` and preserve the listing payload or
mapped HTTP error. These operations send a fixed, chain-free exception and the
bounded exception class. They omit the request because the URL can identify a
document. Companion logs use fixed messages and skip log-event promotion.

Identifier import and resolve report unexpected provider failures under
`identifier_import` with operation `source_normalization_failed`,
`source_import_failed`, or `source_resolve_failed`. Each event uses a fixed,
chain-free error, carries only the provider exception class in runtime context,
and omits the request. Rejected service bearers have a separate report that
also records the bearer kind. Companion warnings use fixed text and skip log-event
promotion. A reporting failure preserves the per-item response.

Identifier import and resolve close every acquired document-source provider
inside a `finally` block. Close failures report once under component
`identifier_import` at level `warning` with operation
`source_import_normalization_provider_close_failed` or
`source_resolve_normalization_provider_close_failed` for the batch
normalization provider, and `source_import_provider_close_failed` or
`source_resolve_provider_close_failed` for per-item providers. Each report
uses a fixed, chain-free message (`Document-source provider close failed`),
carries only `exception_type` in context, fingerprints on
`[operation, exception_type]`, and sets `include_request=False`. Companion
warning logs use fixed messages and skip log-event promotion. Cleanup and
reporting failures preserve the committed import or resolve result, queued
`BackgroundTasks`, and any primary exception.

Upload intake reports checksum provider failures under component `upload_intake`
and operation `checksum_lookup_failed`. The report carries a fixed, chain-free
error and the exception class. Intake removes the staged upload and returns the
usual 503 even if reporting fails. An ordinary license denial returns 403 and
produces no event.

The PDF pipeline must commit the main file's artifact paths before publishing
readiness. A missing file row or a rejected write fails the job with a fixed
curator message. The existing `process_pdf_document_failed` report owns this
failure. A failed optional hierarchy write reports separately under
`document_pipeline` with operation `pipeline_hierarchy_metadata_write_failed`
and only the exception type in context. Processing continues with the resolved
hierarchy. Both outcomes survive reporting failures.

When the pipeline records a failure or cancellation, a rejected file, SQL, or
search-index status write gets its own `document_pipeline` event. The operations
are `pipeline_failure_file_status_write_failed`,
`pipeline_failure_sql_status_write_failed`, and
`pipeline_failure_index_status_write_failed`. Each report carries a fixed
message and the exception class, or the index helper's error code when it
returns an unsuccessful result. The SQL operation covers the whole session,
including rollback and close. Even if cleanup and reporting both fail, the
pipeline still attempts the index update and preserves the original outcome.

When the final search-index metadata write fails, the paper import can complete
in SQL while the Library still shows stale status or chunk counts. The writer
reports `pipeline_final_index_metadata_write_failed` under `document_pipeline`
with a fixed, chain-free error and only the exception class in runtime context.
The writer also owns failures opening its Weaviate session. The connection
passes the original exception to the writer without logging it. Companion
warnings from the writer skip log-event promotion.

When a chunk write fails after its caller cancels, the cancellation handler
waits for the write and reports `pipeline_cancelled_storage_write_failed` under
`document_pipeline`. The report carries a fixed, chain-free error and the
exception class. This includes failures opening the chunk worker's Weaviate
session, which delegates reporting to the storage caller. For main-paper
storage, the final search-index status write (`processing_status="failed"`,
`embedding_status="failed"`) also delegates reporting ownership to the storage
caller (`caller_reports_failure=True`), drains through repeated cancellations,
and reports a rejected result (`error_code`) or raised connection/client
exception (`exception_type`) as a fixed, request-free
`pipeline_failure_index_status_write_failed` event under `document_pipeline`.
The caller receives its original cancellation even if the final status write or
reporting fails. A successful write during cancellation produces no report.

When an ABC file listing has a converted supplement whose `source` names a file
missing from the same listing, the ABC adapter leaves that file out and reports
one warning under component `document_source` and operation
`converted_source_not_listed`, with tag `provider`, a fixed fingerprint of
those two codes and context holding only the hashed `artifact_id_hash` and
`source_artifact_id_hash`. The exception is fixed and chain-free; file names,
the reference and raw ids are omitted. The companion WARNING log names the raw
ids and the reference and skips event promotion. The paper's other files are
still listed.

If a request is cancelled while acquiring a paper lock, acquisition and any
necessary release finish in the background. Under `document_files`, a failed
acquisition reports `paper_lock_acquire_failed_after_cancel` and a failed release
uses the usual `paper_lock_release_failed` operation. Both warnings omit HTTP
request metadata (`include_request=False`), carry only the exception type as
failure detail, and preserve the request's cancellation.

When a paper delete (`DELETE /weaviate/documents/{document_id}`) or single-file
removal (`DELETE /weaviate/documents/{document_id}/files/{file_id}`) exhausts
the database connection pool, `documents` reports
`paper_delete_db_pool_exhausted` or `file_removal_db_pool_exhausted` and
returns HTTP 503. The context contains only `document_id_hash` and
`exception_type`. The fingerprint groups by operation and exception type.
Ordinary contention for the paper lock or busy paper rows returns HTTP 409
without an event.

The Weaviate delete helpers own `weaviate_client` / `paper_delete_index_failed`
for exceptions during index deletion, including initial connection and session
reconnect failures. Both connection boundaries delegate reporting with
`caller_reports_failure=True`. The event groups by operation, step and
exception type. Its context contains only `document_id_hash`, `step`
(`chunk_wipe`, `parent_object` or `search_entries` for the combined helper),
and `exception_type`. An incomplete bulk wipe retains its separate
`paper_delete_chunk_wipe_incomplete` event with the deleted, matched and
failed counts. The HTTP endpoint returns “The paper could not be deleted.
Please try again.” for a failed deletion with status 500. Its catch-all handler
reports `documents` / `paper_delete_failed` with the same context and grouping
as the pool-exhaustion handler. It covers ownership verification, lock acquisition
and the tenant-scoped parent status lookup before cleanup. This lookup reads
only the indexed processing status and delegates connection and query failures
to the endpoint. An absent parent permits the existing chunk cleanup on retry.
Missing-parent and stale-status warnings use the document hash.

These exception reports use fixed, chain-free errors and `include_request=False`.
Their companion warnings carry `sentry_skip_event=True` and omit raw IDs and
exception text. A reporter failure preserves the HTTP response or the helper's
failed result.

After destructive cleanup starts, a cancelled delete drains under
`paper_operation_lock` before delivering `asyncio.CancelledError`. The index
helpers retain ownership of index failures during the drain. Other drain
failures, including stored-file removal and database pool timeouts, report
once under `documents` / `paper_delete_cancelled_drain_failed`. The fixed,
chain-free report omits the request, groups by operation, step and exception
type, and includes only `document_id_hash`, `step` and `exception_type`.
The companion warning skips event promotion. Cancellation propagates even if
reporting fails.

When an ordinary (non-cancelled) HTTP paper delete fails during stored-file
removal or PostgreSQL record deletion, it avoids raw `logger.error` promotion
and `raise_sanitized_http_exception` double-capture: it reports once under
component `documents` and operation `paper_delete_cleanup_failed` with
`include_request=False`, a fixed, chain-free error, a low-cardinality
fingerprint of `(operation, step, exception_type)`, and context holding only
`document_id_hash`, `step`, and `exception_type`, logs one sanitized companion
warning (`sentry_skip_event=True`, omitting raw document IDs and raw exception
details), and answers the client with the same sanitized HTTP 500 response.

If stored-file removal fails after the CLI deletes a paper's chunks, the CLI
retains the index parent and SQL owner for retry. It reports
`weaviate_client` / `paper_delete_stored_file_cleanup_failed` once with a
fixed, chain-free error and the exception class. The event omits the request,
and companion warnings skip event promotion. Index rejections use the existing
index helper's report. The CLI displays its fixed message and error code.

When upload intake (`upload_intake_service.py`) or identifier import
(`identifier_import.py`) compensates after a pre-commit or post-commit failure
(or cleans up a newly staged duplicate PDF) and staged PDF removal fails,
compensation retains any remaining Weaviate and SQL document ownership rather
than stranding a private PDF on disk, logs a sanitized companion warning
(`sentry_skip_event=True`), and reports once under component `pdf_jobs` or
`document_sources` and operation `intake_compensation_file_cleanup_failed` with
`include_request=False`, a fixed, chain-free error, a low-cardinality
fingerprint of `(operation, component, pre_commit|post_commit)`, and context
holding only `document_id_hash`, `sql_committed`, and `weaviate_retained`.

Both intake services report `intake_compensation_index_cleanup_failed` when
index deletion returns an unsuccessful result or raises directly. The event
includes `document_id_hash` and `sql_record_committed`, plus
`failure_kind=delete_unsuccessful` for a failed result or `exception_type`
for a thrown exception. Results containing `error` or `chunks_failed` have
already been reported by the Weaviate client. Intake skips its own SQL delete
after any index failure and whenever `postgres_deleted` indicates the client
handled SQL cleanup.

An unexpected exception that stops committed compensation reports
`intake_compensation_aborted` with `document_id_hash`, `exception_type`, and
the step that failed (`undispatched_job_mark_failed`, `paper_lock_acquire`,
`active_job_check`, or `committed_cleanup`). When an identifier import cannot
mark its undispatched job failed, it reports before taking the paper lock and
retains the job, SQL owner, index, and stored files.

If cancellation arrives during an active-job lookup or lock release, the
service still reports a failed lookup once and propagates cancellation after
releasing the lock. A competing paper lock or active job
ends compensation quietly. Both operations group by operation and intake
component, omit the request, and use fixed, chain-free errors. Companion warnings carry
`sentry_skip_event=True`. The original intake failure reaches the caller even
if the reporter raises.

Both intake services verify candidate SQL duplicates against the tenant-scoped
search index with `weaviate_client.document_exists` without opening a nested
SQL session. A stale SQL row is removed only when the existence check explicitly
returns `False`. When the Weaviate connection or existence lookup raises or
returns a non-boolean result, intake preserves the SQL owner, logs a sanitized
companion warning (`sentry_skip_event=True`), and reports once under component
`pdf_jobs` or `document_sources` and operation `duplicate_index_lookup_failed`
with `include_request=False`, a fixed, chain-free error, a fingerprint of
`["duplicate_index_lookup_failed", component, exception_type]`, and context
holding only `exception_type`. The Weaviate connection delegates failure
reporting to the caller so connection outages report once with the original
exception class. Reporting failures preserve the duplicate outcome and log a
sanitized fallback warning with `sentry_skip_event=True`.

When post-Weaviate PostgreSQL cleanup fails inside `weaviate_client.delete_document`,
CLI document deletion (`weaviate_client/cli.py`), or an intake compensation
fallback SQL delete, the failure is never dropped in a suppressed warning alone:
it logs one sanitized companion warning (`sentry_skip_event=True`) and reports
once under component `weaviate_client` (or `pdf_jobs` / `document_sources` for
fallback SQL cleanup) and operation `paper_delete_sql_cleanup_failed` with
`include_request=False`, a fixed, chain-free error, a low-cardinality
fingerprint of `(operation, component, exception_type)`, and context holding
only `document_id_hash` and `exception_type`.

When a provider or its file storage is unavailable, supplement downloads produce
one warning per affected operation. Each warning uses a fixed, chain-free error
and the operation name as its single fingerprint entry. Reports omit the
request and carry only file counts in the operation-specific context. Companion
warnings use fixed messages and `sentry_skip_event=True`.

- A file listing reports `file_listing_download_unavailable` under
  `document_source`. `checked_count` counts checks attempted in this listing
  and `unavailable_count` counts those that ended in a download outage. If a
  sibling check fails, the listing reports completed outages before propagating
  the error, even when the caller normally reports outages from the returned listing.
- A supplement add reports `supplement_add_download_unavailable` under
  `document_files` after ready files commit if a converted-text or original-PDF
  download outage left out at least one chosen file. An identifier import also
  reports this warning when it finishes the add with zero files added and at
  least one download outage. Its context contains `chosen_count`, `added_count`
  and `unavailable_count` (chosen files left out due to an outage). Both the
  standalone add job and the identifier import delegate reporting for their
  internal file checks to the add, including checks during conversion polling.

Ordinary file refusals in a listing or partial add stay quiet. When every chosen
file is left out, the standalone add job reports only `supplement_add_nothing_added`,
unless cancelled or all files were already in the paper. This warning under
`document_files` has a fixed fingerprint and carries the hashed `document_id`
and a structured `refusals` list in file order. Each entry contains only
`reason_code`, `measured_value`, `limit_value` and `artifact_id_hash`.
`DOCUMENT_MAX_FILES_PER_PAPER` caps the number of detail entries (default 20).
`reason_counts` counts all refused files by reason, including files beyond the
cap. `omitted_count` gives the number of files without a detail entry and is zero
when all entries fit. These diagnostics are available in both content-redaction
modes. The warning omits the request, filenames, references, curator information
and raw text.

When a provider rejects a service-reader bearer, the worker that handles
`DocumentSourceLoginExpired` reports one error. A standalone add reports
`supplement_add_service_bearer_rejected` under `document_files`. A supplement
wait reports `supplement_stage_service_bearer_rejected` under `document_sources`.
Both use a fixed, chain-free error, include the exception class and
`bearer_kind="service"`, and omit the request. Expired curator logins stay
quiet. For either bearer, the add records `login_expired` for unfinished files
and the wait pauses with `auth_expired`, even if reporting fails.

`run_supplement_add_job` and `add_files_to_paper` own sanitized runtime
reporting under component `document_files` (omitting request metadata, grouping
by operation, using fixed chain-free messages with only the exception
class—plus fixed internal `error_code` for invariant checks—and marking
companion logs with `sentry_skip_event=True` so promoted logs never duplicate
events):

- `supplement_add_finish_failed` (warning): post-commit index piece-count or
  cache update failure after files are ready, carrying the hashed `document_id`
  and exception class in a fixed chain-free message (`include_request=False`,
  companion warning with `sentry_skip_event=True`). `update_document_piece_count`
  passes `caller_reports_failure=True` so Weaviate reconnect failures emit only
  this event; committed files and the completed job stay intact even if
  reporting fails.
- `supplement_add_provider_cleanup_failed` (warning): provider `aclose()`
  failure, isolated so committed, failed, or cancelled durable job outcomes are
  preserved.
- `supplement_add_timed_out` (error): expiry of the supplement add job's own
  deadline (`asyncio.timeout`) when uncommitted; upstream dependency
  `TimeoutError` before the job deadline routes to `supplement_add_failed`, and
  a deadline racing with an already-committed ready transaction preserves the
  completed job without a timeout failure report.
- `supplement_add_internal_invariant_failed` (error): internal invariant
  `SupplementAddError` (`stored_file_path_mismatch`, `owner_without_subject`).
- `supplement_add_failed` (error): unexpected job failures, including provider
  acquisition/initialization failures, unavailable or broken provider Markdown
  validators (`DocumentSourceMarkdownValidatorUnavailable`, rather than a
  `markdown_invalid` file refusal), Weaviate connection failures (via
  `caller_reports_failure=True`), upstream timeouts, post-commit errors, or
  failures during cancellation, reported once without re-raising raw exceptions
  into background-task auto-capture. Main-paper imports, post-import supplement
  waits, provider-converted manual supplement uploads, and benchmark source
  conversions likewise route `DocumentSourceMarkdownValidatorUnavailable`
  through their existing sanitized operational failure owners
  (`pdf_jobs.execute_provider_markdown`, `supplement_stage`,
  `manual_provider_supplement_failed`, and `document_conversion_source`) rather
  than classifying the document as invalid content or completing silently.
- `supplement_add_job_status_write_failed` (error): failed durable `pdf_jobs`
  terminal status write (`mark_failed` or `mark_cancelled`), sanitized so raw
  SQLAlchemy parameters never escape to background-task auto-capture, primary
  failure reports are not dropped, and `asyncio.CancelledError` is never
  replaced.

Manual supplement uploads report a terminal provider outage once under
`document_files`. The `manual_supplement_provider_unavailable` warning has
phase `conversion_request` or `converted_text_download`. The read-only poll
uses `manual_supplement_conversion_poll_unavailable` with phase
`reference_lookup`, `conversion_status`, or `artifact_listing`. Both warnings
omit the request and use a fixed message. Recovered reads, expired logins,
and ordinary file refusals stay quiet.
A failed artifact listing leaves a status outage pending unless the listing
itself reports a newer outage. A successful status read clears a pending
status outage. When the wait or import deadline skips the last status read,
the final listing resolves that outage only if it contains the converted
artifact for this upload.
If the wait expires during a read or retry sleep, the poll reports the last
unresolved outage once and keeps the `not_converted_in_time` reason even if reporting fails.

For provider-converted manual PDF uploads, the worker checks the stored copy
against the original byte count and SHA-256 before indexing. A mismatch rolls
back the staged files and row and fails the job. The worker attempts one
`manual_provider_supplement_failed` report with exception type
`_StoredPdfIntegrityError`. It omits the request, paths, filenames and digests.

If a manual upload cannot unlink a spooled supplement PDF, `_safe_unlink`
reports one warning under `document_files`. Local PDF uploads use
`manual_pdf_supplement_spool_cleanup_failed` and provider-conversion uploads use
`manual_provider_supplement_spool_cleanup_failed`, including during spool
write rollback. The event omits the request, path, filename and raw storage
error text. An already absent file is quiet. Cleanup drains preserve the
original job outcome or cancellation even if the reporter fails.

When a cancel or resume request ends a supplement wait, the service commits
the terminal state before removing the spool file. A failed unlink leaves
the job marked for the recovery sweep. The service attempts one
`terminal_wait_spool_cleanup_failed` warning under `pdf_jobs`, grouped by
operation. The fixed error omits the request, paths, filenames and underlying
exception. Even if reporting fails, cancellation returns its committed result
and an expired resume returns HTTP 409.

When an advertised PDF page-provenance sidecar cannot be downloaded due to
an outage, manual uploads and supplement adds emit
`supplement_page_provenance_download_unavailable` with only
`unavailable_count` in its operation-specific context. The PDF can still be
attached without page numbers, including when the reporter fails. A provider
validation refusal (for example, HTTP 422) also leaves the PDF without page
numbers and emits no outage warning.

Expected curator cancellations (`PDFCancellationError`), ordinary business
refusals (`paper_not_completed`, `FileListingUnavailable`), and
all-files-already-in-paper outcomes stay quiet. Reporting failures themselves
are caught and logged with `sentry_skip_event=True` so they never abort durable
job status updates or corrupt file state.

On cancellation (deadline `asyncio.CancelledError` or curator `PDFCancellationError`),
a supplement add waits for the active write or leftover cleanup. A failed
leftover cleanup during that wait reports
`supplement_add_cancelled_leftover_cleanup_failed`. A failed row or artifact write during
that wait reports `supplement_add_cancelled_mutation_failed`. The pipeline owns
chunk write failures once range reservation finishes. If rollback of an uncommitted
add fails before deleting its rows, only that add's surviving `pending` rows are
demoted to `failed` so a retry can clear them (if that fallback demotion fails, it
reports `supplement_add_rollback_row_fail_failed` without masking the original
rollback error). When rollback targets an already-deleted paper and both piece
deletion and stored-file cleanup fail, the secondary stored-file cleanup failure
reports `supplement_add_deleted_paper_file_cleanup_failed` without masking the
piece-deletion error. If rollback of an uncommitted
add fails while handling cancellation, it reports
`supplement_add_cancelled_rollback_failed`, including Weaviate reconnect failures
whose connection reporting is delegated to the caller so no duplicate error log is
promoted. `store_added_file_pieces` also marks its companion `StorageError` log to
skip event promotion because the supplement add or job boundary owns reporting. If
a deadline cancels rollback of a write failure, rollback finishes draining, the
displaced write failure reports once as `supplement_add_displaced_write_failed`,
and cancellation propagates. These supplement reports use `document_files`, group
by operation, omit request metadata, and carry only the exception class as failure
detail. The caller receives the original cancellation after cleanup.

An unavailable provider during an on-demand supplement conversion request reports
`supplement_conversion_request_failed` at warning level under `document_sources`.
The report contains a fixed message and omits request data and provider details.
A conversion permission denial leaves out the waiting files. A refused curator login
ends provider work with that login and preserves settled file outcomes. Both stay quiet.

The supplement stage of an import (`supplement_wait.py`) sends no event for a
supplement left out for the provider's reasons or for time (not converted,
conversion failed, not converted in time), none for transient listing retries
that recover, none for ordinary curator or shutdown
cancellations, and none for a curator login that expired
(`DocumentSourceLoginExpired`, which pauses the supplement wait until the curator signs in). When a terminal provider read outage (`DocumentSourceUnavailable`,
such as HTTP 5xx, transport failure, or timeout on reference lookup, conversion
status, or artifact listing) during the initial listing, exhausted polling retries, or pre-add
revalidation actually leaves one or more chosen files out and the stage
completes normally, it reports once at level `warning` under component
`document_sources` and operation `supplement_stage_listing_unavailable` with
`include_request=False`, fingerprint `[operation, phase]`, fixed tags
(`failure_category="dependency_outage"`,
`failure_type="DocumentSourceUnavailable"`, `phase` in
`initial_listing` / `poll_exhausted` / `pre_add_revalidation`, and `provider`
when set), and counts-only context (`chosen_count`, `added_count`,
`unavailable_count`, `failed_read_count`). The exception is the fixed,
chain-free "Document source unavailable while listing supplements"; companion
warnings carry only counts and `phase` with `sentry_skip_event=True`, and
reporting failures preserve the completed job outcome. Slot acquisition (including queued database reads, heartbeats, and queued
cancellation writes) and stage execution share one failure boundary in
`_run_guarded`. When the stage fails unexpectedly while queued or running, it
reports once under component `document_sources` and operation `supplement_stage`
with `include_request=False` and only the allowlisted tag `failure_type` (the
exception's type name, preserved through `report_runtime_exception` and
`before_send`). The exception is the fixed, chain-free "Supplement stage failed"
(or "Supplement stage launch failed" if launching the worker task fails after
the main paper commits); paper, file names, the reference, the curator and any
text are omitted. Reporting is best effort: if Sentry delivery raises, its
companion warning skips log-event promotion and the worker still attempts the
named terminal failure write (`outcomes.failed`) and releases only a slot it
actually acquired. If that terminal failure write itself raises, the worker logs a fixed message
and exception class with `sentry_skip_event=True` (no raw traceback or SQL
parameters) and reports a sanitized "Supplement stage terminal write failed"
event under the same `document_sources` / `supplement_stage` contract with
`phase="terminal_write"` so it stays distinguishable from the primary failure
even when content redaction is enabled, rather than letting raw database errors
escape the detached task. The companion primary-failure log likewise uses a
fixed message and exception class with `sentry_skip_event=True`. The main paper
stays usable. An error after the stage's job was made terminal elsewhere (the
curator deleted the paper, which can make a listing fail, or a dead-wait
cancel) is not a stage failure: no event, nothing more written.

When the worker fails to launch, the upload service calls `mark_failed` on the
supplement job. If that write also fails, the service reports
`supplement_stage_terminal_write_failed` under `pdf_jobs`. The supplement job
may still appear active. The completed main paper stays available.

### Topic-tag curator group refusal

The Alliance topic-tag builder reports `resolve_curator_mod` under
`topic_entity_tag` when the authenticated curator has zero or multiple valid MOD
groups. The tag cannot be finalized. The event contains a fixed error message
and groups by operation and refusal reason. It omits request data, group names,
curator identifiers and paper content. The finalizer stops the run with a typed
refusal. Chat exposes a fixed membership-specific message, and the chat, flow
and batch failure handlers leave capture to the package.

### Typeahead signing configuration

When multiple backend workers lack a shared signing secret, the typeahead
service reports `typeahead_misconfigured` under `curation_workspace_typeahead`
once per rejected search. The report uses a fixed message and `multiworker=true`
and omits request data and secret values. The search returns HTTP 503 even if
reporting fails. Disabled searches and single-worker deployments stay quiet.

### Submission transport

The curation workspace reports an unexpected transport exception under
`curation_workspace` as `submission_transport_failure`. The `phase` tag
distinguishes `submit` from `reconcile`. The event omits request data and
uses a fixed message. The companion warning records only the phase and skips
log promotion. The attempt stays pending even if reporting fails. Adapters
own reporting for outages they classify and return as results.

### ABC topic-tag direct submission

The Alliance adapter reports `abc_direct_submission` under `topic_entity_tag`.
Each enabled preflight that detects a configuration failure reports once with
`phase=preflight` and a fixed `failure_type` of `missing_base_url`,
`invalid_base_url` or `invalid_source_ids`. If both settings fail, the event
identifies the URL problem and the validation response retains both errors.

Corpus check outages and uncertain writes use `preflight` and `write`
respectively, with a fixed transport, HTTP or response-format reason. Events
omit request data, configuration values and upstream details. Disabled
submission, corpus refusals, authorization failures and ordinary validation
errors stay quiet. Reporting failures leave validation results unchanged and
uncertain writes pending for the curator to verify in ABC.

## Sensitive Database Wrappers

Some exception types should not be logged or captured directly. SQLAlchemy
`IntegrityError` and similar DB exceptions can include statement params. If
those params might contain curator text, prompts, custom-agent definitions,
feedback, or flow definitions, create a small sanitized wrapper.

Pattern:

```python
class _ResourceDatabaseError(RuntimeError):
    """Sanitized database failure safe for logs and Sentry."""


def _sanitized_resource_db_error(orig_type_name: str) -> _ResourceDatabaseError:
    try:
        raise _ResourceDatabaseError(f"Resource save failed ({orig_type_name})") from None
    except _ResourceDatabaseError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized
```

Call this from the raw exception handler after rollback, passing only
`type(exc.orig).__name__` or another safe derived value. Tests should assert:

- rollback happened;
- public HTTP detail is unchanged;
- reported exception is the sanitized wrapper;
- `__traceback__` exists;
- `__context__` and `__cause__` are `None`;
- fake sensitive text is absent from logs and reported exception text.

## Dev Smoke Testing

Synthetic HTTP smoke endpoints are guarded by both `DEV_MODE=true` and
`SENTRY_SYNTHETIC_TEST_ENDPOINTS_ENABLED=true`:

```bash
curl -X POST http://127.0.0.1:8000/api/observability/sentry/synthetic-unhandled
curl -X POST http://127.0.0.1:8000/api/observability/sentry/synthetic-caught-alert
```

Leave `SENTRY_SYNTHETIC_TEST_ENDPOINTS_ENABLED=false` outside a narrow dev
smoke. After a smoke, verify those routes return 404 when disabled.

For path-specific smoke tests, prefer an in-container Python script that imports
the deployed module, monkeypatches only the failing dependency in process,
initializes Sentry, calls the real handler, flushes Sentry, and queries Sentry by
a unique `logger_name`. This avoids adding permanent test-only routes.

Every dev smoke should record:

- deployed commit and `SENTRY_RELEASE`;
- health check result after deploy;
- synthetic smoke ID;
- Sentry group and event ID;
- exact public HTTP response;
- redaction checks proving fake secrets/content are absent;
- post-smoke health and fake-route 404 checks.

## CloudWatch, Logs, Langfuse, And Sentry

CloudWatch and Docker logs are verbose operational logs. They may include local
diagnostic detail that is too noisy for Sentry, but they must never include
secrets. Curator or document content in logs requires an explicitly reviewed
exception and should not be introduced incidentally while adding Sentry
instrumentation.

Sentry is for actionable application error events:

- unhandled backend exceptions;
- backend exception/error logs promoted through `SENTRY_LOG_EVENT_LEVEL`;
- explicit handled 5xx failures;
- caught runtime/background failures that would otherwise disappear in logs;
- enough bounded context to locate the affected component and release.

Langfuse is for canonical LLM traces, model calls, token/cost analysis, and
TraceReview. Under the default errors-only Sentry configuration, Sentry
receives no performance transactions, profiles, or `gen_ai.*` spans; error
events still carry hashed session/document/flow/trace correlation tags so
operators with a known Langfuse trace, session, document, or flow ID can hash
it and search Sentry for matching error events without storing raw identifiers
in Sentry. When an installation explicitly opts into Sentry AI monitoring,
Tier 2 manual `ai_curation.*` spans may duplicate bounded, scrubbed
prompt/tool/output context while upstream Sentry/OpenAI prompt capture stays
off unless explicitly enabled, and busy Sentry transactions may compact
non-GenAI child spans according to `SENTRY_TRANSACTION_RETAINED_SPANS_MAX`.

The current CloudWatch-to-Sentry bridge is intentionally deferred. Until that
ticket is implemented, do not try to convert every log line into a Sentry event.
Add explicit Sentry captures at meaningful application failure boundaries.

## Frontend Capture

The Studio SSE reader posts unexpected protocol failures to the authenticated
`POST /api/agent-studio/chat/protocol-error` endpoint. The backend runtime
facade groups these events by failure category under `chat_stream_protocol`.
The request accepts only the parser's reason and an optional session hash
computed in the browser (the first 16 hex digits of SHA-256, prefixed with
`sha256:`). Chat recovery proceeds independently of report delivery. Expected
terminal events, including Stop, complete without a report.

Frontend/browser Sentry capture is optional and currently deferred unless a
dedicated frontend DSN and redaction plan are added. Do not enable browser
session replay or capture curator-entered form/document text without a separate
review.

## Review Checklist

Before merging a new Sentry-reporting path:

- no secret or content-like values are used as tags, exception messages, extras,
  or custom context;
- sensitive raw exceptions are wrapped and exception chains are severed;
- public HTTP details remain stable;
- 4xx paths are not reported unless there is a deliberate security reason;
- framework auto-capture and explicit helper capture do not duplicate the same
  handled failure;
- tests assert capture behavior and redaction using fake sensitive strings;
- `.env.example` documents any new operational limit or feature flag;
- dev smoke evidence includes release, event ID, and redaction checks for
  runtime-affecting changes.

## TraceReview Error Reporting

TraceReview owns `trace_review/backend/src/observability.py` and an isolated Sentry
client. Configure `TRACE_REVIEW_SENTRY_DSN`,
`TRACE_REVIEW_SENTRY_ENVIRONMENT`, and `TRACE_REVIEW_SENTRY_RELEASE` in the
deployment environment. The application and standalone Compose files pass these
settings to TraceReview, which uses its own DSN and content policy. A blank
TraceReview DSN disables reporting. A configured DSN requires
HTTPS by default (production uses `https://sentry.alliancegenome.org` with
`SENTRY_ALLOW_INSECURE_DSN=false`). The shared `SENTRY_ALLOW_INSECURE_DSN=true`
setting permits HTTP only for isolated local/private smoke tests. Invalid DSNs
and core SDK
initialization failures stop TraceReview startup with a sanitized error.

Only explicit score, search, extraction, analysis, session, configured
feedback-service, and operational authentication failures create events. Auth
failures use fixed `auth_configuration`, `auth_validation`, `auth_login`,
`auth_callback`, `auth_callback_invalid_client`, `auth_logout`, and `auth_proactive_refresh` categories,
without identifiers or exception content. Expected credential, session, and OAuth
state/verifier rejections (4xx) remain quiet. Session exports aggregate failures into
one event with category counts and a hashed session ID. Ordinary missing traces,
feedback 4xx responses, absent optional feedback configuration, and health probes
remain quiet. A listed trace that disappears during a session export is counted
as an incomplete-export failure. A failed Langfuse listing during sibling discovery
on either TraceReview API emits one `session_listing` event with a hashed session
ID and propagates the original listing error. Intentional discovery budget stops
retain their existing partial response and do not generate outage alerts.

Events contain fixed operation/source tags, SHA-256 identifier hashes, and category
counts. They contain no raw exceptions, stack locals, prompts, trace payloads,
request data, credentials, or responses. Automatic SDK integrations are disabled;
a dedicated empty scope and a final allowlist discard ambient enrichment. Reporting
and shutdown are best effort and preserve application results. Langfuse
remains the source of full trace evidence.

Focused tests use an in-memory SDK transport to verify event serialization and
privacy without contacting Sentry. Deployment acceptance still requires verifying
ingestion against the configured TraceReview project and deployed release.

Both trace search APIs return HTTP 400 for malformed timestamps before contacting
Langfuse or reporting to Sentry. An upstream search failure returns HTTP 502
and triggers one metadata-only `search` report when Sentry is enabled. Provider
configuration failures retain HTTP 503. All three responses omit the submitted
values and underlying exception text.

TraceReview score-provider errors propagate as unavailable extraction results;
only a successful empty score response produces a zero score count. Exact-trace
APIs return 404 for `TraceNotFoundError` and 503 for provider failures. Score
errors are reported at the extractor and carry a typed marker so API handlers
do not report them again. Session export retains per-trace failures in its
partial bundle and counts each score failure once in its aggregated event.


### Operational failures with preserved application behavior

When a paper has both a USD budget and a pricing snapshot, its first model call
with nonzero usage that the snapshot cannot price triggers a request-free
`paper_run_budget_unpriced_usage` alert. Recorded spend excludes that call
until it can be priced. The run continues with wall-clock protection, even if
alert delivery fails. Omitting either setting disables this alert.

Both backends report an operational provider failure during proactive browser session refresh as
`auth_proactive_refresh`. Concurrent requests sharing one failed token exchange make one
reporting attempt, even if the reporter raises. A later exchange can report independently.
The main backend includes only the exception class as failure detail.
Both omit request data, tokens and provider responses. A successful exchange that returns an
invalid ID token, a principal without a subject, or a non-null refresh token of the wrong type
triggers the same report before any replacement cookie is staged. Both code exchange and
refresh accept an omitted, null, or string refresh token. Other types raise a sanitized
`OIDCProviderResponseError`. Rejected grants stay quiet. Both backends continue to authenticate the request
with the current valid token even when reporting fails. If the session has already expired,
both backends reject an undecodable or subjectless replacement with HTTP 401 before staging
cookies. This credential rejection produces no operational report.

Authentication login/callback boundaries explicitly report provider outages and malformed protocol responses. OIDC discovery HTTP failures, including upstream 4xx responses, are classified at the configured-issuer boundary as provider response errors and reported through the sanitized authentication facade. Discovery does not exchange user credentials. During authorization-code exchange, both apps report a structured `invalid_client` rejection once and keep `invalid_grant` quiet. For code exchange and proactive refresh, the shared OIDC runtime raises `OIDCProviderResponseError` on HTTP 404, 405, or 408 from the configured token endpoint without inspecting the body. Each host reports the failure once without request data. Token-endpoint rate limits and server failures still alert. The main app records the failure category in `runtime_exception.type` so it survives content redaction. It omits callback request metadata to keep the authorization code out of the event. Expected invalid tokens and state mismatches remain quiet. Code-exchange failures retain HTTP 400 in the main app and HTTP 503 in TraceReview, including when reporting fails. Main login retains its 503 response. Durable trace-file writes and benchmark reader-progress writes report sanitized failures while preserving best-effort diagnostics/progress; reporting itself must not interrupt work. Events contain fixed messages and exception types, never provider payloads, SQL, paths, or credentials.

Application execution IDs used for file storage are canonical 32-character lowercase hex IDs, including when Langfuse is absent. File export does not depend on telemetry being configured. Saved-flow execution resolves the requested document filename through owner-authorized persistent metadata, independently of active-document UI state.
