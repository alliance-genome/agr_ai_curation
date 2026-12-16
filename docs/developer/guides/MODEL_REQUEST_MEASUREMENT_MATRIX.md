# Model Request Measurement Matrix

Every model request the backend sends is measured at the provider boundary and
checked against known provider field limits before it is sent (ALL-1279 /
KANBAN-1836). This page maps each runtime entry path to its measurement point
and the test that proves it. The regression guard
`backend/tests/unit/lib/openai_agents/test_model_request_measurement_coverage_guard.py`
fails when a new path bypasses measurement or a new OpenAI client construction
site is not listed here.

## Why

On Sep 22 2026 the final `ask_chat_output_specialist` step of a gene-expression
flow sent 1,422,809 characters of `instructions`; OpenAI accepts at most
1,048,576 and rejected the request. The enclosing flow's
`provider_context_preflight` logged 4,339 characters because that preflight
measures application-assembled input only (no instructions, no tool schemas,
no later-turn history), and streamed specialists had no equivalent.

## Measurement points

There are two measurement points and no per-call-site instrumentation.

1. **Agents SDK model resolution.**
   `backend/src/lib/openai_agents/model_request_measurement.py`
   `install_model_request_measurement()` wraps the SDK's per-turn model
   resolution (`agents.run_internal.run_loop.get_model`, pinned SDK 0.25.0).
   Every `Runner.run`, `Runner.run_streamed` and `Runner.run_sync` turn resolves
   its model there, whatever the `RunConfig`, so each turn's model is wrapped in
   `MeasuredModel`. It measures the arguments handed to the provider adapter
   (`get_response` / `stream_response`) before the adapter sends anything, then
   attaches provider-reported usage from the response. Installed by
   `backend/main.py` `create_app()` before Sentry initializes, and at import by
   `lib/openai_agents/runner.py` and `lib/openai_agents/streaming_tools.py`
   (and transitively by every module that imports the runner). The wrapper is
   installed on `turn_preparation.get_model`; `run_loop.get_model` is rebound
   only while it is still the SDK function, so a foreign wrapper such as
   Sentry's OpenAI Agents integration (which resolves
   `turn_preparation.get_model` at call time) reaches it in either install
   order without recursion.
2. **Direct provider clients.** Code that calls an OpenAI client without the
   Agents SDK passes the bound request method to
   `call_measured_direct_request(surface=..., provider=..., api=..., kwargs=..., call=...)`,
   which measures the exact request keyword arguments, enforces limits, sends,
   and records usage.

## Runtime entry path matrix

| Runtime entry path | Code path | Measurement point | Transport | Test |
| --- | --- | --- | --- | --- |
| Standard chat supervisor, every turn | `api/chat*` -> `runner.run_agent_streamed` -> `Runner.run_streamed` | SDK resolution -> `MeasuredModel.stream_response` | WebSocket (default) or HTTP | `test_daniela_instructions_blocked_before_provider_streamed`, `test_streamed_usage_comes_from_terminal_response` |
| Flow supervisor | `flows/executor.execute_flow` -> `run_agent_streamed` | SDK resolution | WebSocket or HTTP | same as above |
| Streamed specialists (incl. flow chat-output and formatter steps) | `streaming_tools.run_specialist_with_events` -> `Runner.run_streamed` (and its structured-finalization retry run) | SDK resolution | WebSocket or HTTP | `test_daniela_instructions_blocked_before_provider_streamed`, `test_importing_specialist_or_studio_runtime_alone_installs_measurement` |
| Fan-out builder extraction (`EXTRACTION_FANOUT_MIN_ITEMS` > 0) | `streaming_tools.run_specialist_with_events` -> `fanout_extraction.FanoutExtraction`: planner and check passes -> `Runner.run_streamed`; parallel writers -> `run_agent_with_owned_openai_resources` -> `Runner.run` | SDK resolution | WebSocket or HTTP; each writer on its own provider | `test_planner_three_writers_tidy_and_code_finalize`, `test_every_runner_call_site_installs_measurement` |
| Supervisor-invoked specialists (`as_tool` wrappers) | `agents/supervisor_agent.py` -> streaming tool -> `Runner.run_streamed` | SDK resolution | WebSocket (default) or HTTP. Eager chat specialists reuse the parent provider. Grouped-tool specialists and flow steps own a provider per run. | `test_concurrent_grouped_chat_specialists_each_get_a_fresh_connection` |
| Non-streamed specialists and domain validators | `domain_packs/validator_dispatch` -> `run_agent_sync_with_owned_openai_resources` -> `Runner.run` / `Runner.run_sync` | SDK resolution -> `MeasuredModel.get_response` | WebSocket or HTTP | `test_daniela_1_42m_instructions_blocked_before_provider_nonstreamed`, `test_sdk_retry_attempts_are_each_measured` |
| Flow validators | `flows/executor` validator step -> streaming tool | SDK resolution | WebSocket or HTTP | covered by the streamed specialist path |
| One-shot helpers: hierarchy resolution, figure-locator resolution | `pipeline/hierarchy_resolution.py`, `pipeline/figure_locator_resolution.py` -> `run_agent_with_owned_openai_resources` -> `Runner.run` | SDK resolution | WebSocket or HTTP | `test_one_shot_helper_runner_entry_is_measured` |
| Bounded validation reviewer | `validation_review/reviewer.run` -> `Runner.run` | SDK resolution; import-time measurement installation and episode admission | WebSocket or HTTP | `test_real_runner_factory_tools_and_measured_seam_with_fake_provider`, `test_importing_specialist_or_studio_runtime_alone_installs_measurement` |
| Agent Studio authoring chat | `agent_studio/openai_runtime.stream_agent_studio_run` -> `Runner.run_streamed` (and `Runner.run`) | SDK resolution; deferred tool definitions sized separately | WebSocket or HTTP | `test_agent_studio_run_measures_visible_and_deferred_tools`, `test_output_schema_visible_and_deferred_tool_definitions_are_separate` |
| Later tool-loop turns | SDK run loop resolves the model again each turn | a new `MeasuredModel` per turn | any | `test_every_tool_loop_turn_is_measured_with_single_large_tool_result`, `test_accumulated_small_tool_results_counted_and_warned` |
| SDK-managed retries | `get_response_with_retry` / `stream_response_with_retry` re-invoke the wrapped model | per-turn attempt counter (`attempt`) | any | `test_sdk_retry_attempts_are_each_measured`, `test_blocked_request_is_not_retried_by_sdk_retry_policy` |
| Transport-internal retries | OpenAI HTTP client `max_retries` (including `OPENAI_COMPATIBLE_HTTP_MAX_RETRIES`) and WebSocket reconnect-before-first-event retries resend the same payload inside one SDK attempt | covered by that attempt's record; not counted separately | HTTP / WebSocket | not separately observable |
| OpenAI-compatible providers (Gemini, Groq, OpenRouter) | `lib/openai_agents/config.py` `get_model_for_agent` builds provider-bound SDK models | SDK resolution; provider-aware limits | HTTP (chat completions) | `test_compatible_provider_is_measured_not_blocked_by_openai_field_limit` |
| Native in-loop context compaction (chat, supervisors, specialists, validators, saved/custom flows, batches) | Shared `MeasuredModel` adds Responses `context_management`; SDK retains opaque compaction items | Normal response usage, `context_management`, `compaction_output_count`, `context_view`, durable `runtime.context_view` timeline | HTTP and WebSocket | `test_context_compaction.py`, `test_model_context_view.py`, `test_context_compaction_measurements_survive_timeline_extraction` |
| Actual-capacity standalone compaction | `context_capacity.NativeCapacityRequest` -> measured direct callback | `call_measured_direct_request`, generation span and benchmark invocation reservation | HTTP | `test_context_capacity.py`, `test_context_compaction.py`, direct-compaction accounting tests |
| Input-token preflight | Same final native boundary | `runtime.context_capacity` counters/latency and failure outcome; no generation or invented billed usage | HTTP for HTTP/WS runs | exact wire counting and count-failure tests |
| Benchmark model routing | `lib/openai_agents/benchmark_routing.py` `BenchmarkTelemetryModel` | SDK-resolution `MeasuredModel` wraps this delegating adapter; no second measurement inside its delegate | Inherits selected model | `test_benchmark_adapter_composes_with_measurement_once` |

Agent Studio keeps the same top-level instructions when the curator switches tabs.
On OpenAI Responses requests, the wrapper inserts guidance for the active tab
alongside the current curator, draft, selected-agent and trace context immediately
after the latest user message or application event. Tool continuations use the
same placement. Native capacity checks count the injected message on generation
requests. Non-OpenAI Chat Completions providers receive this context in their
system message. The durable SDK session retains the original conversation items.

For a saved flow, the last supervisor request can end with a step tool call.
Once all steps have completed and every configured file or chat output has been
delivered, the SDK ends the run at the tool result. TraceReview links the result
to the call by its ID. Inspection-only follow-ups and flows that display the
supervisor's answer still have a closing model request.

Embedding requests are not model-context requests and are out of scope.

## OpenAI client construction sites

The guard compares these with the code. A new site must be measured and added.

| Module | How its requests are measured |
| --- | --- |
| `lib/openai_agents/runner.py` (`SafeAsyncOpenAI`, default and owned clients) | SDK models resolved per turn; `responses.compact` wrapped |
| `lib/openai_agents/config.py` (`get_model_for_agent`, compatible providers) | SDK models resolved per turn |
| `lib/openai_agents/prompt_utils.py` | `call_measured_direct_request` |
| `lib/validation_review/decisions_transport.py` (called by `quick_check.py` for Decisions API, `strict_skip` default and `shadow` modes) | Not measured here. Decisions requests carry typed questions, not a model context with instructions, tools or history, and are sent when `VALIDATION_REVIEW_QUICK_CHECK_MODE` is `strict_skip` (default) or `shadow` via the configured `VALIDATION_REVIEW_QUICK_CHECK_PROVIDER` (`openai` or `gemini`). Each check logs its own provider, model, latency and token counts in a `review_quick_check.strict_skip` or `review_quick_check.shadow` trace event and reports usage to the paper-run budget; they are not charged to review-episode token reservations |

## What one measurement record contains

Each SDK-level request attempt (and each direct-client call) produces one record: a `model_request_measurement` INFO
log line (numeric sizes and small labels only; `extra.model_request_measurement`
holds the full record) and a `runtime.model_request_measurement` extraction
trace event, which is mirrored to Langfuse as an EVENT observation.

| Field | Meaning |
| --- | --- |
| `measurement_scope` | `model_request` (this record) versus `application_payload` (the older `provider_context_preflight`, which sizes application-assembled data before the SDK adds instructions, tool schemas and history) |
| `measurement_basis`, `transport_payload_observed` | `agents_sdk_model_call` measures the adapter arguments; the final wire frame (HTTP body or WebSocket frame) is built inside the SDK and is not separately observed. `direct_client_kwargs` measures the exact client request |
| `outbound.instructions` | characters and UTF-8 bytes of the `instructions` field (exact) |
| `outbound.input` | input/history size, items by role, `tool_calls`, `tool_results` (count, total, largest with tool name), reasoning items, `loaded_deferred_tool_definitions` (from `tool_search_output` items: `count` is loaded function/custom definitions with namespace members flattened, `namespaces` the namespaces returned, `definition_chars` their definition sizes, `names` the loaded application tool names, `chars` the full items); `tool_calls.tool_search_calls` counts hosted searches |
| `outbound.tools` | `initially_visible` and `deferred` function tool definitions (name, description, parameters schema), hosted tool types, `namespace_headers` (count and size of the namespace name/description headers the model sees for deferred tools), handoffs. Hosted tools other than hosted MCP are sized by type and name only; their provider-side definitions are not observable |
| `tool_surface` | run-level record from the shared tool-surface compiler (ALL-1280), cumulative through this response: `runtime`, `agent_key`, `mode` (`deferred`, `eager_policy`, `eager_provider_unsupported`), `fingerprint`, eager/deferred/namespace counts and chars, `declared_names`, `deferred_names`, `searches`, `loaded_names`, `called_names`, `loaded_not_called`. Qualified wire names (`namespace.tool`) are normalized to application tool names |
| `outbound.output_schema` | structured output schema size, or null for plain text |
| `model_visible` | instructions + input + initially visible tools + handoffs + output schema, with `estimated_tokens` (characters / 4, labelled `estimate_basis`) |
| `deferred_tools` | definitions transported for hosted tool search; `loaded_status=provider_managed` because the provider decides what it loads during the response |
| `provider_managed` | components this process cannot observe: `previous_response_history`, `stored_conversation_history`, `prompt_template`, `hosted_tool_search_loaded_definitions_this_response` |
| `provider_usage` | `status=reported` with provider input, cached input, output and reasoning tokens, or `not_reported` (never zero-filled), `not_sent` for a blocked request |
| `prompt_cache` | `key` (the `prompt_cache_key` sent), `source` (`application`, `agents_sdk_generated`, `unrecognized`, `not_set`), `tool_surface` (digest of the tool definitions an application key is bound to, else null) and `cached_input_share` (provider cached input tokens / input tokens, null until usage is reported) |
| `outcome` | `completed`, `incomplete`, `failed`, `provider_error`, `cancelled`, `consumer_closed`, `stream_closed_without_terminal_event`, `blocked_before_send` |
| correlation | `trace_id`, `session_id`, cost-context `run_id` / `workflow_id` / `job_id` / `node_id` / `activity` / `document_id`, `agent_name` / `agent_id` / `agent_role`, `attempt`, SDK `sdk_trace_id` / `sdk_span_id`, `provider_response_id`, `provider_request_id` |

## Prompt cache key (ALL-1284)

Every native OpenAI runtime (supervisor, flow supervisor, specialists,
validators, formatters including chat output, the figure-locator and hierarchy
classifiers, the structured-output retry agent and Agent Studio) sets
`ModelSettings.extra_args["prompt_cache_key"]` through
`config.build_model_settings(..., prompt_cache=PromptCacheIdentity(...))` or
`config.prompt_cache_extra_args`, so the Agents SDK never derives its own
per-session or per-run key for them. The key is
`<agent key>:p<prompt digest>t<tool surface digest>`:

- the prompt digest covers the agent key, the model id and the static prompt
  layers (`PromptLayerBundle.static_prefix()`: every layer before the per-run
  runtime context), so runs, sessions and documents of one agent share it and a
  prompt or model change moves it. The flow supervisor's instructions are
  generated in code from the saved flow, so its static basis is the saved
  flow's id, name and definition: editing the flow moves the key, a code-only
  change to the generated wording does not (that costs one cache miss);
- `MeasuredModel` binds the tool surface digest per request from the tool and
  handoff definitions actually sent (name, description, parameter schema,
  strictness, deferred loading, namespace and its description, hosted tool
  search presence), independent of order. Validator batch and single-item tool
  surfaces therefore get different keys, and tools rebuilt per run with
  identical schemas keep the same key.

OpenAI-compatible providers get no application key.

Cost is not recorded here. It stays on the SDK response/generation span
(`observability/cost_tracing.py`), which TraceReview counts once per provider
response id. The measurement event is an EVENT observation, never a GENERATION,
so it cannot add a second cost; `provider_response_id` joins the two, and the
span's `cost_context.model_request_id` equals this record's `measurement_id`
for every attempt, including cancelled and failed ones.

## Usage on the generation observation (ALL-1288)

Every SDK model attempt's generation observation carries the model and usage,
or a `cost_context.usage_status` saying why it has none. Missing usage is never
written as zero tokens.

| `usage_status` | Meaning |
| --- | --- |
| `recorded` | provider usage attached (`langfuse.observation.usage_details`, `gen_ai.usage.*`) with `llm.model_name` |
| `inconsistent` | provider usage has impossible token buckets; not attached |
| `provider_omitted` | the provider returned a terminal response without usage (including the SDK's zero `Usage()` substitute) |
| `failed` | the attempt errored before usage was returned (`attempt_outcome=error`) |
| `cancelled` | the stream ended before the provider's terminal event: cancelled or closed by its consumer (`attempt_outcome=cancelled`) |

The span also records `requested_model`, `provider` and `attempt` from the
measured request. OpenInference exports the request input once as `input.value`
(`hide_input_messages`); its per-message copies previously overflowed the
128-attribute span limit on long tool loops and evicted model, usage and cost
context (695 of 712 usage-less production generations, Sep 16-22 2026). Cost
attributes and span-start identity are also written last before the span ends,
so a large payload can no longer evict them.

Both flattened copies are hidden (`hide_input_messages` and `hide_output_messages`): `input.value` and `output.value` already carry the full request and response, and Langfuse stores those as the observation input and output.

A streamed turn that fails or is left incomplete after the provider returned usage raises inside the SDK before the span's usage is set, so the generation reports `failed` while the ALL-1279 measurement record holds the provider usage. Join them on `model_request_id` (= `measurement_id`) to recover it.

## Limits and warnings

| Setting | Default | Effect |
| --- | --- | --- |
| `OPENAI_INSTRUCTIONS_MAX_CHARS` | 1048576 | Blocks a native OpenAI Responses request whose `instructions` exceed the limit, before sending. Other providers and fields are measured, not blocked. |
| `MODEL_REQUEST_WARNING_ESTIMATED_TOKENS` | 250000 | Warning only (log + `warnings` in the record). |
| `MODEL_REQUEST_TOOL_RESULT_WARNING_CHARS` | 200000 | Warning only, for one tool result. |

No application token or cost cap blocks scientific work. A blocked request
raises `ModelRequestBlockedError` (a `PayloadContractViolation`, category
`provider_request_blocked`, component `openai_responses.instructions`) naming
the agent, measured size, limit, setting and trace/run references. The SDK
retry policy cannot resend it. Callers report the step as failed with that
message; nothing is trimmed and saved application data is untouched.

## Sentry

A blocked request is reported once through
`report_payload_contract_violation` with fingerprint
`[payload_contract, provider_request_blocked, openai_responses.instructions]`,
compact size/limit/setting context and hashed trace/session/flow tags. Repeats
for the same agent and component in the same trace or run are logged, not
captured again, and `before_send` drops events that re-report an exception
already captured (`raise ... from`, `exc_info`, or the exception passed as a
log argument; implicit `__context__` chains are distinct failures and are not
dropped). Size
warnings and normal paging do not create Sentry events. If Sentry is
unavailable, the structured `payload contract violation` log line and the
original error remain.

When Sentry's optional OpenAI Agents integration is enabled, it wraps the
`MeasuredModel` returned by resolution, so its response-model span attribute
(set from `_fetch_response`) is not populated; its client spans still record.

Alert delivery is a separate release-validation step: a returned event id
proves local capture only. Verify ingestion and delivery through the existing
production alert rule (see `SENTRY_OBSERVABILITY.md`) with one controlled event.
