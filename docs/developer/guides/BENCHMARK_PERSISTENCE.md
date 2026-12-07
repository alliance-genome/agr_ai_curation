# Benchmark PostgreSQL persistence

PostgreSQL is the benchmark execution system of record. A benchmark job stores
the canonical suite specification and complete resolved plan alongside their
suite, catalog, plan, configuration, code, and aggregate-input digests. Each
resolved plan cell is also projected into a relational row so workers and
readers can claim and page work without loading the plan JSON.

The public persistence schema is project-agnostic. Input provenance consists
only of a registered `resolver`, opaque `reference`, `version`, and SHA-256
`digest`. Source documents and other input binaries are never stored in these
tables.

## Ownership and lineage

### Versioned read and control API

`BENCHMARK_API_ENABLED` exposes `/api/v1/benchmarks/jobs` (default false).
Read and control operations do not require provider execution enabled. New work
additionally requires `BENCHMARK_EXECUTION_ENABLED`; workers independently need
both execution and worker gates. Production Compose keeps all three false.

The API and SSE transport settings are passed to the backend process; the
dedicated worker receives the ordinary-event retention setting. Production
hard-disables API admission and execution even if host environment overrides
are present. Development API availability is independently configurable.

The job list returns summaries without resolved plans or envelopes. Resume a
page by passing `next_cursor.created_at` as `cursor_created_at` and
`next_cursor.job_id` as `cursor_job_id`, retaining the same status filter.
For `/{job_id}/cells`, pass `next_cursor.position` as `cursor_position` and
`next_cursor.cell_id` as `cursor_cell_id`. Both cursor fields are required
together; job timestamps require a timezone. `limit` is positive and capped by
the configured repository maximum. Null `next_cursor` means the last page.

`GET /{job_id}` returns the frozen plan and execution identity digests;
`GET /{job_id}/cells/{cell_id}` returns the complete stored envelope and result
digests. Running cells can have null result fields; unavailable does not mean
an empty successful result. Reads require `benchmark:read` and always retain
owner scope, including service-principal ownership.

`GET /{job_id}/cells/{cell_id}/invocations` pages the cell's complete stored
invocation telemetry. Pass `next_after_ordinal` as `after_ordinal` for the next
page; null marks the current end. Clients inspecting active cells should refresh
because new invocations can still arrive. Fields include requested/actual route,
attempt and sequence, digests, status, latency, tokens and billed amount/unit/source.
Unavailable fields stay null, including cost; measured zero stays zero. Decimal
billing amounts serialize as strings to preserve precision. Preparation accounting
remains distinct in durable preparation events, not invented target invocations.

`GET /{job_id}/cells/{cell_id}/stages` returns stage-page schema version 1.
It uses the same `after_ordinal`/`next_after_ordinal` pagination and ownership
rules. Ordinals are assigned under the cell's worker lock. Each occurrence has
its own UUID, frozen semantic stage ID, role, node/binding identifiers, attempt,
optional parent occurrence, status, and start/end/elapsed measurements. An agent
used at several flow nodes therefore remains distinguishable. Invocation
`stage_execution_id` points to an occurrence, not a model route slot.

Stage durations cover their runtime intervals, including nested work. Do not
sum parent and child intervals or overlapping validators to estimate wall time.
Async runtime adapters use `async with` for stage measurements: start and finish
callbacks run off the event loop and are awaited before work or return proceeds.
Synchronous validator threads use `with` on the same measurement helpers.
Pipeline checkpoints likewise run off the event loop, with each database session
created, committed, and closed within its worker thread. Cancellation stops the
async wait, not SQL already running in a thread; existing cell/attempt/lease
fences reject late writes after terminalization. Cancellation during a stage or
pipeline body does not start a new completion checkpoint while unwinding:
`wait_for` must be able to finish cancellation before terminalizing the cell.
Failed-cell terminalization marks unfinished stages `interrupted` with
`CellTerminated`; unfinished stage/pipeline completion timestamps and durations
remain unknown. External worker cancellation leaves recovery to the existing
lease-expiry path. Normal completion and ordinary failures still await their
completion checkpoints. Checkpoint failures invalidate
the trial even if a validator converts the exception into unresolved output.
Single, batch and graph-attached validator intervals include result finalization
and handled-error conversion. A handled validator exception records a failed
stage with only its exception type; the normal unresolved result can still allow
the enclosing flow to complete. This does not turn unresolved biological matches
into execution failures. Preflight/selection work that does not dispatch a
validator remains part of the source-stage interval, not an invented model run.

Parent provider-call attribution uses the SDK tool-call ID scoped to its emitting
stage, not response arrival order or the most recent provider invocation. Native
Responses and OpenRouter Chat Completions register these IDs before handing tool
results to the SDK. The retained link contains no tool arguments. Reused IDs from
different calls in the same stage are ambiguous and remain unknown. Automatic
runtime work without an initiating model tool call also keeps a null parent
invocation; its parent stage still identifies where the work belongs.
`BENCHMARK_MAX_TOOL_CALL_LINKS_PER_CELL` defaults to 10000 and bounds this
request-local attribution index. Parallel validator threads share atomic provider
sequence reservations and invocation limits.
Cell detail separately exposes versioned `timing` with boundary
`preparation_through_target`: worker document preparation, authorization, and
target execution, measured using a monotonic clock. `queue_delay_ms` covers
cell creation to worker claim, not that execution interval. Pipeline end and
elapsed values remain null if the process never records its exit. Historical
cells without a pipeline start return null timing rather than reconstructed
provider-call sums. The portal omits that unknown field from historical retained
metadata to preserve its original hash.
Interrupted work may retain a start with null end and elapsed time; recovery
does not substitute the discovery time or zero. Historical invocations have
unknown attribution. `BENCHMARK_MAX_STAGES_PER_CELL` bounds retained occurrences
and fails before additional stage work starts when exhausted.

The portal imports all bounded stage pages before publishing a terminal cell,
validates parent and invocation links within the same cell/attempt, and retains
stage-aware metadata as `execution-import/v2`. Existing imports without stages
retain their v1 shape. Raw successful result artifact bytes and digests are
never rewritten by this projection.

`POST /{job_id}/cancel` requires `benchmark:cancel` and returns the resulting
job detail. Repeating cancellation of terminal or cancellation-requested work
is idempotent. `DELETE /{job_id}` requires `benchmark:delete`; unknown,
foreign-owned and already deleted jobs all return 204. Nonterminal jobs,
prepared jobs and retained rerun ancestry return a sanitized 409
`lifecycle_conflict`. It never removes document/vector resources. Prepared
documents and their recovery receipts remain retained indefinitely.

Lifecycle validation/not-found/conflict errors use
`{"detail":{"code":"…","message":"…"}}` without echoing invalid inputs.

`GET /{job_id}/events` returns `text/event-stream`. Durable rows use
`event: benchmark.event`, JSON data containing the event type/payload/timestamp,
and `id: <job UUID>:<sequence>`. Reconnect with that exact `Last-Event-ID`.
`job.status` is a current status/counter projection without a durable event ID;
terminal status closes the stream. Closing a browser connection never cancels
execution or creates a rerun. Heartbeat comments use the configured interval.

Expired replay history returns 410 `event_history_expired` with `resume_after`;
refresh job/cell status, then reconnect with that cursor. A gap discovered after
streaming starts is an explicit `stream.error` followed by close. The stream
does not silently treat retained preparation receipts as proof that intervening
ordinary events still exist. Ahead-of-history cursors return 409; malformed or
wrong-job cursors return 422. Authorization is checked again for each subsequent
batch. Authentication failure or database unavailability after headers produces
a stream error, not a successful completion notification.

`BENCHMARK_EVENT_RETENTION_COUNT` bounds ordinary history but never removes
preparation start/completion recovery receipts. Replay batch size, heartbeat and
per-principal/per-process connection count use their documented environment
settings. Responses disable caching and proxy buffering. Connection slots are
released on terminal completion, preflight failure and browser disconnect.

### Persisted ownership

`owner_subject` is the stable OIDC subject for either a user or service
principal. Every repository read and destructive operation is scoped to that
subject. A composite foreign key requires a rerun and its source job to have
the same owner. Each rerun cell points to the matching source cell, and a
database trigger requires that cell to belong to the job named by
`rerun_of_job_id`.

New jobs also require a token-free `curator_context` captured by trusted
admission code from the initiating logged-in AI Curation curator. It stores
the subject, authentication provider, issuer/provider username when present,
local user ID, and frozen authenticated group IDs; it does not store raw
claims, email, cookies, or tokens. This execution
identity is separate from `owner_subject`, which may identify the portal
service. The repository accepts only the typed context, but constructing that
type is not authentication: admission must verify the human and separately
enforce benchmark capabilities, including for explicit reruns.
Capture uses the same provider-group-to-internal-group mapping as ordinary
curator flow execution. For example, `flybase-curators` becomes `FB`; raw
provider role names are not injected into scientific prompts. Standalone agent
construction and execution both receive those frozen active groups.

Migration `j7k8l9m0n1o2` leaves historical contexts NULL rather than guessing a
human from service ownership. New inserts require a context, and a database
trigger prevents its replacement even on queued jobs. The worker rejects
missing or malformed context before reading input bytes. These historical
jobs remain inspectable; they cannot be upgraded into executable jobs by
editing their identity.

Before invoking a target, the worker rechecks the current account and complete
membership through the configured auth provider's token-free resolver, then
the local active user row. For Cognito, the captured issuer must
match the configured user pool, and the returned username and stable subject
must match the receipt. Missing provider locators, disabled accounts, removed
mapped execution groups, unavailable lookups, and unsupported provider types fail closed.
Additional groups do not change an accepted run. The worker overwrites
content-supplied user/group fields with the frozen verified context.

The read-only adapter uses IAM credentials for
[`AdminGetUser`](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_AdminGetUser.html)
and [`AdminListGroupsForUser`](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_AdminListGroupsForUser.html),
not a saved human bearer. Deployment needs those two actions scoped to the
configured user pool; this source change does not grant them. AdminGetUser
contributes to Cognito MAU billing. SDK connect/read timeouts and total attempts
are configured by `BENCHMARK_CURATOR_AUTH_TIMEOUT_SECONDS` and
`BENCHMARK_CURATOR_AUTH_MAX_ATTEMPTS`. The auth adapter is tested with synthetic
responses, not live Cognito.

`auth_runtime.base.CurrentPrincipalResolver` is the provider-neutral extension
contract. The callable accepts only `PrincipalLookupIdentity` (subject,
normalized provider, issuer, optional provider username), with no historical
groups or human credentials, and returns exactly `AuthPrincipal`. It must use
authoritative administrative reads to verify an enabled account, stable
identity and configured issuer, and obtain every current membership page.
For generic OIDC, the issuer and subject identify the account; no Cognito
username is required. Return the normalized provider `oidc` and verified `iss`
in `raw_claims`, matching the authenticated receipt. Cognito additionally
returns its verified `cognito:username` locator.

An installed deployment package can register its resolver in `pyproject.toml`:

```toml
[project.entry-points."agr_ai_curation.current_principal_resolvers"]
oidc = "institution_auth.directory:resolve_current_principal"
```

The entry-point name matches `AUTH_PROVIDER`, and its value is the callable
itself, not a factory. Install the package in both backend and worker images.
The built-in Cognito adapter and package adapters share the same selection
boundary in `src.auth.current_principal`; duplicate registrations (including
attempts to override Cognito) fail closed. Generic OIDC has no standardized
administrative membership API, so an unregistered resolver remains unavailable.
Development bypass cannot authorize durable jobs even with a registration.

Resolvers must raise `CurrentPrincipalDenied` only for authoritative account
absence, disablement or identity mismatch. Infrastructure failures, denied
administrative access and malformed/incomplete responses raise other
exceptions and retain the sanitized operational-failure path. Bound all I/O
with documented environment settings and close resources. Never reuse frozen
claims, accept alternate principal shapes, or return partial memberships.

Each suite case can now carry an explicit `user_query`, copied into the resolved
case and cell and included in their digests. New standalone-agent jobs require
a nonblank query; flows may use their saved instructions without an additional
query. Admission must capture curator intent separately from paper content.
The worker no longer parses paper JSON as runtime arguments: it builds messages,
query, document identity and user/group context from the plan and preparation.

`document_preparation.prepare_frozen_document` provides the internal normal
ingestion operation for a new, already-recorded document identity. It checks
the frozen digest, decodes supported extracted JSON/text/Markdown/XML, verifies
the active local owner, writes exclusive source/element artifacts under a
UUID-only storage path, creates owned SQL/Weaviate documents, and calls the
same hierarchy/chunking/figure/vector pipeline as normal imports. Original
page metadata is retained. The SQL file hash is a scoped duplicate key; the
vector metadata checksum is the raw source checksum. Existing document IDs
cannot be replayed. Failures retain identified partial state for explicit
cleanup, not automatic repeated model calls.

The worker calls this operation through its preparation coordinator. Durable
tracking is available through `BenchmarkPreparationRepository`, using
`document_preparation.started` and `.completed` job events. `begin()` locks
the active leased job, verifies snapshot ownership/membership, and either
records a fresh document ID or returns the completed receipt for that same
job/snapshot. The caller must commit the start before performing preparation.
A started-only history is uncertain and cannot authorize a retry. Completion
requires the recorded ID and frozen digest, with a live lease and no requested
cancellation. The lease is checked again after obtaining the row lock.

`PreparationStageCheckpoint` now commits a fenced `document_preparation.stage`
event before each artifact, vector-document, hierarchy, chunking, figure-location,
vector-storage, and ready stage. Frozen preparation requires this callback;
normal imports can continue using the shared indexer without a benchmark
checkpoint. Lease/cancellation errors are checked outside the hierarchy
fallback. Events identify preparation separately and record cumulative elapsed
milliseconds with `measurement="elapsed_time_only"`; they do not claim
per-provider invocation, token, embedding, or cost measurements.

`preparation_service.prepare_job_document` now coordinates current curator
authorization, the committed journal start, verified snapshot bytes,
normal ingestion with committed stage checkpoints, and committed completion.
It obtains identity from the immutable job context, not caller-supplied paper
data. Reuse rechecks authorization and returns the completed receipt without
repeating indexing. Real PostgreSQL tests verify a separate connection sees
the start before vector creation, and that revoked authorization blocks reuse.

Benchmark source preparation, snapshot upload, and frozen-document preparation
queue text clean-up on the same single executor used by imports in each backend
process. The standalone benchmark worker initializes its own executor before
claiming work. On shutdown it stops the claim loops, drops queued clean-ups,
and waits for any running clean-up to finish.

Preparation SQL transactions, snapshot reads, artifact work, and shared ingestion
SQL run in worker threads. Each session is created, used, and closed in the same
thread. The coordinator commits the start and releases the job lock before
reading storage, allowing lease renewal during a slow snapshot read. A failed or
interrupted read therefore retains a started-only journal, which cannot authorize
replay. Cancelling an await cannot stop an already-running thread; its transaction
may finish, but the cancelled coordinator cannot advance to paid preparation.
Worker lease renewal and cell terminalization also run off the event loop so a
blocked database operation does not prevent other tasks or timeouts from running.

The worker keeps its heartbeat and cell timeout around preparation and target
execution, then rechecks authorization after preparation. The target invocation
observer is installed only around target execution, not around preparation.
Four-format integration tests now exercise the worker, real coordinator,
journal, verified blob reads, files, SQL, normal chunk serialization and storage
verification, the real agent benchmark adapter, and the package-exported
`read_chunk` tool through successful cell
completion. The tool returns frozen text and deterministic evidence spans from
the properties emitted by normal storage. A different document ID cannot read
those chunks. Model/vector network calls and the target model are synthetic.
The synthetic model stream emits canonical structured output and separate
completion text; the actual adapter/worker persist the structured result and
durable invocation route/token fields, preserving unavailable billing as NULL.
The coordinator passes the connection wrapper to storage, which opens its own
session inside its worker thread; a raw SDK client is not that interface.

Production readiness still requires trusted submission capture, prepared-copy
library/API isolation and cleanup, and complete preparation accounting.
These tests do not validate live embeddings or provider execution. Cleanup must
not be inferred from terminal job status alone: cancelled executor/thread work
can outlive the asyncio caller. The SQL-only `delete_terminal_job` rejects jobs
with a preparation-start event, retaining their recovery identities rather than
erasing the journal and orphaning copies. Jobs without preparation retain their
existing terminal deletion behavior. Prepared copies are retained until a
quiescence-aware vector/file/SQL cleanup lifecycle is provided.

Before recording successful preparation and on every reuse, the coordinator
verifies the active SQL owner, completed benchmark document status, exact
UUID-scoped artifact paths, original source SHA-256/size and processed JSON
SHA-256 recorded in the receipt. Missing files, altered bytes and replacement
symlinks fail closed without re-indexing. This verifies file integrity, not
immutability of the separate vector collection. The canonical curator document
access guard now returns 404 for benchmark copies, including the shared guard
used by rename/delete/re-embed and viewer routes. Its SQL-owned listing keeps
only papers whose `document_kind` is `library`. Internal
ingestion and document-tool ownership paths are separate and remain available.
Phantom cleanup excludes benchmark SQL rows from its missing-vector deletion
pass, because preparation creates SQL before vectors. Weaviate-backed library
listing reads owner-scoped benchmark IDs from SQL and adds a contains-none ID
filter before both page retrieval and aggregate counting. Existing search/date
filters are combined with that exclusion, and final SQL ownership filtering
also excludes benchmark rows. Other document-selection surfaces still need an
audit; these filter tests use the installed SDK and mocked vector responses.
The detailed-library helper also rejects owned benchmark copies from SQL before
contacting vectors; chat document load/session hydration use this helper.
Ordinary batch admission excludes benchmark rows from its owned-document query.
Direct flow and custom-agent test APIs reject persisted benchmark document IDs
before starting their runtime. This narrow exclusion does not replace existing
ownership or request validation; internal benchmark execution bypasses these
curator-only API boundaries and retains normal document-tool access.

## Durable worker boundary

The `benchmark_worker` Compose service is the only asynchronous execution
process. It reads input bytes exclusively through
`BenchmarkSnapshotRepository.read_verified`; it never invokes a remote input
resolver or receives delegated source credentials. The worker polls and claims
nothing unless both `BENCHMARK_WORKER_ENABLED` and
`BENCHMARK_EXECUTION_ENABLED` are true. Both default to false, and the
production Compose definition fixes both gates to false.

The standalone entrypoint (`python -m src.lib.benchmarks.worker`) loads its own
prompt cache from the deployment-local database and loads group configuration
before constructing worker loops. Startup failures stop the process before any
job is claimed. The worker reads existing prompt rows; it does not synchronize
YAML prompts or agents, migrate the database, or run the API lifespan. Deployment
setup must provide the migrated database, synchronized agent/prompt definitions,
and installed runtime configuration/packages. Agent definitions, schemas and
flow builders use their existing configuration loaders during construction.

After required startup succeeds, the worker initializes optional Langfuse using
the existing `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`
settings. Missing configuration or tracing initialization failures do not prevent
execution. On exit or cancellation, it stops worker loops before a best-effort
Langfuse flush. Disabled entrypoints skip this prompt/group/tracing startup and
the claim loops. Normal Python imports still require the backend's embedding
configuration and tokenizer resources; the gates do not remove those import
dependencies.
This process initialization does not provision Weaviate or provider credentials;
document preparation still needs the normal storage, embedding and provider
dependencies described above.

Worker concurrency defaults to one. `BENCHMARK_WORKER_CONCURRENCY`,
`BENCHMARK_WORKER_LEASE_SECONDS`, `BENCHMARK_WORKER_HEARTBEAT_SECONDS`, and
`BENCHMARK_CELL_TIMEOUT_SECONDS` tune the isolated worker lifecycle. A provider
call is checkpointed as a running invocation before dispatch. Every heartbeat,
invocation update, cell result, and terminal job update requires the current
lease owner and an unexpired lease.

## Lifecycle and deletion

Jobs use `queued`, `running`, `completed`, `completed_with_failures`,
`cancel_requested`, `cancelled`, or `failed`. Cells use `queued`, `running`,
`succeeded`, `failed`, or `cancelled`. Database checks keep timestamps, leases,
counters, envelopes, and failures consistent with those states.

Once a job, cell, or invocation is terminal, a database trigger rejects all
updates. A cell cannot become terminal while an invocation is running, and a
terminal cell rejects later invocation inserts, updates, or deletes. Only terminal
jobs may be hard-deleted. That deletion cascades to the job's cells, invocations,
and replay events; references from later reruns remain restrictive so lineage
cannot be silently severed.

An expired running cell is never requeued. Startup recovery locks the affected
job and cell rows, fails any running invocation, and terminalizes the cell with
`{"category":"interrupted_uncertain","retryable":false}` in one transaction.
Queued sibling cells remain claimable. Repeating interrupted work requires a
new linked rerun job.

## Results, paging, and replay

### Human admission boundary

The submission dependency validates the AI Curation `auth_token` session cookie
through the configured application provider. It ignores the retired
`cognito_token` cookie. Service callers instead supply an ephemeral
`X-Benchmark-Curator-Authorization: Bearer …`
credential for that same execution target audience. A portal login token issued
for a different client is not implicitly trusted. Audience verification remains
enabled; provisioning a new cross-client trust relationship is not part of this
API implementation.

Benchmark orchestration authorization remains separate. Non-service callers
must match the curator's subject; only the existing verified Cognito M2M profile
may have a distinct service owner. The ABC delegated-source header cannot
establish human identity. Sending both `auth_token` and the curator header returns HTTP 401.
`BENCHMARK_CURATOR_AUTH_MAX_BYTES` defaults to 8192 for the human credential.

Admission captures only the existing token-free execution receipt, then checks
current provider membership and an active local account. Unsupported provider
lookups and unavailable authorization fail closed. The provider and SQL lookup
run off the event loop with a thread-owned database session. Both new-job and
rerun admission consume this boundary; the private portal bridge is separate.

`POST /api/v1/benchmarks/jobs` accepts a `suite` and its resolved `plan`, with
the same idempotency header and admission limits as rerun. New keys resolve
authoritative routes from current visible database agents, configured models,
and compatible installed flow templates. Catalog and execution share the normal
curation flow filtering/resolution logic. Missing agent queries are rejected
before input materialization. The submitted plan must match current resolution.

The database reservation precedes catalog lookup and source materialization.
Concurrent identical requests share one admission outcome; accepted retries
return the original job without consulting the current catalog, sources, or
snapshot storage. Inputs are frozen before cells become queueable. Source
delegation is dropped before queue serialization. A failed materialization is
recorded as a sanitized terminal admission failure, not a runnable job; retrying
that key replays the failure. An intentional new attempt uses a new key.

Different experiment keys may use the same paper concurrently. Snapshot receipt
insertion converges on the existing owner/source/version/digest identity and
verifies the winning immutable blob without overwriting its provenance.

`POST /api/v1/benchmarks/jobs/{job_id}/rerun` accepts JSON `{"cell_ids": []}`
(all failed cells) or an explicit list of failed-cell UUIDs from a terminal job.
It requires `Idempotency-Key` (1–255 printable ASCII characters without spaces),
run capability and fresh trusted human admission. The bounded JSON body is read
only after authorization; `BENCHMARK_ADMISSION_MAX_BYTES` defaults to 1 MiB.
Source credentials are rejected because reruns reuse immutable input snapshots.
Success is 202 with `job_id`, `replayed`, and a `Location` status URL. An identical
key/selection replays; a different selection conflicts. Original context/results
are preserved, and extra newly granted groups do not change the rerun context.
The parent job lock serializes rerun admission with guarded deletion.
The configured cell limit applies to the resolved new selection, including
empty-list/all-failed requests. Accepted replay is independent of subsequent
limit changes; rejected new admissions retain their deterministic failure.

Lifecycle HTTP errors use `{"detail":{"code":"...","message":"..."}}`.
Authentication failures from shared dependencies are normalized within this
versioned router; existing authentication headers are preserved. OpenAPI
documents the error model, including validation errors instead of FastAPI's
default request-echo schema. Expired event history adds `resume_after` to detail;
the stream itself uses `stream.error` frames after response headers are sent.

Caught catalog, current-curator authorization, and post-header event-stream
dependency failures report through the canonical observability facades. Reports
retain only an operation and exception type in a sanitized wrapper, with no
raw provider/SQL text or chained sensitive exception. Expected authorization
denials remain unreported 4xx responses. Public error envelopes and durable
failed-admission replay remain unchanged.

The PostgreSQL lifecycle acceptance suite exercises HTTP submission through
worker claim/cell/invocation persistence and back through result/event APIs.
Synthetic preparation/auth/provider adapters avoid live document or paid model
work. It verifies normal document-ID/query inputs (not whole-paper inlining),
token telemetry with unknown cost retained as null, and revoked curator access
failing the cell before provider dispatch. These fixtures do not certify live
preparation or provider connectivity.

Successful cell envelopes are JSONB and are accepted only when their serialized
UTF-8 JSON size is at most `BENCHMARK_MAX_ENVELOPE_BYTES` (default 10 MiB).
The repository removes U+0000 from envelope strings and keys before measuring
the JSONB value. If removal gives two fields in the same object the same key,
publication fails. When removal changes the envelope, the digest uses the value
PostgreSQL returns from JSONB. Envelopes without U+0000 retain their original
digest. The separate binary result artifact retains the original output.
The repository installs the configured limit transaction-locally and a database
trigger computes the authoritative size, so direct writes retain the default
bound and cannot forge `envelope_size_bytes`.
Job and cell list projections intentionally exclude envelope JSON; cell detail
is the complete-result boundary.

Resolved agent cells consume the validated structured object in
`STRUCTURED_RESULT.data.result`; the text in `RUN_FINISHED.data.response` is
not an extraction result. Document-aware agents receive the same normal
`DocumentContext` for construction and streaming/tool execution.

Direct builder agents also use the normal per-run evidence, extraction workspace,
and resolver state for their package-declared tools. Their backend finalizer owns
the extraction payload; ordinary model completion text cannot replace it.
The finalized payload passes through the same domain-validator dispatch as a
curator's specialist run, using the actual agent and authenticated curator context.
Validator findings remain in the result; missing finalization or a validator
execution failure fails the run. This does not create a
supervisor handoff or write chat extraction records, and it does not change builder
agents to schema-based model output. Each run has its own tool-state bindings.
The catalog includes the active model-backed validator slots for each direct
extractor and excludes targets whose validator agents are not visible to the
curator. Deterministic validators do not need model routes.

Resolved flow cells require a successful `FLOW_FINISHED.data` receipt, then
resolve its extraction references through persisted records scoped to the
execution owner, document, flow run, origin session, and FLOW source kind.
Completion status, output attachments, and result-reference metadata are not
stored as extraction envelopes. Missing/out-of-scope references and malformed
envelopes fail the cell. The existing domain-envelope normalizer validates
canonical payloads and converts extractor `curatable_objects` into canonical
`extracted_objects`, preserving authoritative persisted provenance.

Flow output has the versioned shape
`{"schema_version":"benchmark-flow-extractions/v1","envelopes":[...]}`.
Every referenced envelope is retained in receipt order, including a valid
envelope containing zero extracted objects. A flow with no extraction receipt
is not an extraction benchmark success. Multiple envelopes stay distinct:
they are not merged across domain packs or reduced to an arbitrary first
result. This is an execution-result contract, not a scoring policy.

Successful cells also store canonical SHA-256 envelope and execution-result
digests. Invocation rows preserve the frozen route slot, requested and actual
provider/model, reasoning effort, routing attempt, sequence, wall-clock timing,
latency, nullable token counts, failure status, and the provider-reported billed
amount/unit/source tuple. Missing provider values remain null; exact billed cost
is never estimated.

Job, cell, invocation, and event reads use deterministic keyset/ordered
pagination. `BENCHMARK_DEFAULT_PAGE_SIZE` defaults to 50 and requests are
capped by `BENCHMARK_MAX_PAGE_SIZE`, which defaults to 200. Partial indexes
separately support oldest-queued claims and expired running leases. Replay
events have a job-local monotonically increasing sequence allocated while the
job row is locked.

## Benchmark assistance history and runtime

Benchmark assistance uses the existing `chat_sessions` and `chat_messages`
repository with an explicit `benchmark_assistant` kind. Migration
`8c4279ba51ef` extends the two kind constraints without rewriting existing rows.
Existing owner/kind and turn-uniqueness indexes apply to these conversations.
The ordinary curation/Workshop history list's `all` selection deliberately keeps
its existing two kinds; direct curation history and Workshop history expansion
also reject benchmark-assistance sessions.

The dedicated assistant endpoints verify the initiating curator and select
this kind explicitly. Streaming, cancel/replay handling and assistant accounting
use the existing runtime; explicit human proposal acceptance belongs to the
portal. No provider key belongs in the portal.

`benchmarks/assistant_history.py` creates server-identified sessions and persists
turns through the shared repository. A request fingerprint binds each turn ID to
its message and supplied context. Identical retries can replay the first saved
assistant response; changed requests conflict. The existing unique turn indexes
preserve the first completion and its assistant-accounting/proposal payload.
Callers still own authenticated admission, transaction boundaries and the live
executable-run manager; this helper alone does not start or resume provider work.

`benchmarks/assistant_runtime.py` reuses Workshop's protected provider, model,
reasoning and existing environment-configurable turn/output limits. Its current
server-owned tool catalog permits `read_paper_reference_draft`,
`propose_paper_reference_draft`, `list_experiment_drafts`,
`read_experiment_draft` and `propose_experiment_draft`. The portal independently
enforces administrator role and issuer/subject ownership for experiment tools;
context never grants access. Experiment reads inspect saved choices, not readiness.
The proposal tool creates a candidate with the current revision/content hash and
complete name/design for human review. It cannot apply, freeze, prepare, recover
or run an experiment. The shared Workshop runtime stops on valid pending
experiment proposals. History and completed-turn replay project only experiment
proposal/draft UUIDs; the portal reauthorizes and loads review cards independently.
Paper proposal references remain separate. Proposals require human review and are never
applied or published by model tools. No Workshop tools or benchmark
execution/publication controls are inherited. The shared
stream uses a distinct benchmark assistant trace/workflow identity, preserving
Workshop defaults and SDK resource cleanup. Caller cancellation is passed through.
Authenticated `/sessions/{session_id}/turns`, turn `/tool-results` and `/stop`
endpoints expose streaming and the server-side tool relay under `benchmark:assist`.
History retains completion, proposal IDs and separate assistant accounting.
Live activation and broader workspace adapters remain delivery work. A read token
alone must not implicitly authorize paid assistance. The new `benchmark:assist`
capability is independently configured by `BENCHMARK_OIDC_ASSIST_SCOPES` and
`BENCHMARK_OPERATOR_ASSIST_GROUPS` (both deny by default). Its curator dependency
reuses target-audience human verification and the current account/group check.
Read or run permission does not imply assistance; assistance does not imply run,
cancel or delete. No live identity-provider grants are changed by this code.

Conversation history endpoints use `/api/v1/benchmarks/assistant/sessions`:
POST creates an owner-bound conversation; GET lists that human's benchmark
conversations; GET `/{session_id}` returns paginated messages. They require the
API gate, `benchmark:assist`, and current target-audience curator verification.
They do not invoke a model. The portal exposes matching backend-only proxy routes
under `/api/assistant/targets/{target_id}/sessions`. Existing session/message
page caps, benchmark default page size, admission cursor bound and catalog response
byte limit apply. Responses are `no-store`; foreign/missing/wrong-kind IDs are 404.
Internal message payloads are not returned as arbitrary JSON in the history API.

Downgrade refuses to narrow the constraints while benchmark conversations exist.
It does not delete or relabel retained conversations. A PostgreSQL rehearsal uses
temporary tables to verify upgrade preservation and transactional downgrade
failure, without applying this migration to a live curation database.
