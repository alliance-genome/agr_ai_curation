# Run history and evidence reads before a model call

ALL-1930 / KANBAN-2325 · Local profile on the runtime at `a5f00edf5`.

History writes were the largest measured cost. With 20 different records
citing one chunk, the PostgreSQL filter took a median **676 ms fresh** and
**27 ms on replay**. Sharing a chunk did not reduce reads across different
outputs. Repeating the identical output did.

## Reproduce

From the repository root, run the [opt-in fixture](../../../backend/tests/integration/persistence/profile_run_history.py)
explicitly. Its filename keeps it outside normal pytest collection. The shell
function tears down the same isolated project even when pytest fails.

```bash
run_isolated() (
  set -e
  compose_test() {
    bash scripts/testing/docker-test-compose.sh "$@"
  }
  trap 'compose_test down -v --remove-orphans' EXIT
  compose_test run --rm "$1" bash -lc "$2"
)

run_isolated backend-persistence-tests \
  'python -m pytest tests/integration/persistence/profile_run_history.py -q -s --confcutdir=tests/integration/persistence'
```

In Symphony, use `bash "${SYMPHONY_BACKEND_TEST_HELPER}" --workspace-dir "$PWD" -- "$@"`
as the body of `compose_test` for both run and teardown. To select only the
in-memory case, append `::test_profile_offline` to the file path. The second
case checks for the disposable `postgres-test` host before requesting the
migrated paper fixture. Compose also starts Redis and Weaviate. Neither receives
fixture requests.

## Workload and checks

Each observation covers **one** SDK input filter invocation with 20 completed
`record_evidence` calls and 20 outputs. Each output has one synthetic span
and source fragment. All chunks belong to one document and file. The fixture
starts after tool execution, so it excludes source issuance and evidence writes.
It uses the real capture, projection, context policy and checkpoint code.

- **Identical** repeats one output under 20 different call IDs.
- **Shared** varies the record ID and entity across 20 outputs citing one chunk.
- **Distinct** also varies the chunk, span and quote across 20 chunks.
- **Fresh** starts with new call IDs, empty history references and an empty
  projection cache. **Replay** resubmits exactly the same items to the same filter.
  These are cold and warm application paths. The process, SQL pool and database
  pages can stay warm.

Both variants mock chunk retrieval with an owner- and document-checked dictionary.
The SQLite variant uses an in-memory history database and simulated readable files.
PostgreSQL uses real history transactions and real owner-scoped file queries.
The fixture checks the source generation around the PostgreSQL run. It exercises
span hash resolution during projection and reads the manifest and checkpoint
through a new store with authorization and payload hash checks. It compares
ordered originals, model-visible record IDs, quotes, chunk indexes, instructions,
completed calls and replay references. An excluded warm-up also checks that
duplicate messages retain separate event IDs across replay.

## Measurement boundaries

Each workload has one discarded pair followed by 20 measured pairs, interleaved
by workload. Times are milliseconds, shown as median / nearest-rank p95
(the 19th sorted value). No timing thresholds apply. Fixture construction,
migrations, recovery verification and cleanup are outside the timers.

- Pre-call covers the SDK input filter. Synthetic first token starts at the same
  instant and ends at the first yield of a fixed local stream. It excludes all
  provider, transport and inference latency.
- Capture excludes the nested manifest write. Context view measures the
  `context_view` record. Checkpoint includes any new projected item writes.
  The total also includes scope checks, copying and filter overhead.
- Store measures synchronous history append wall time including SQLAlchemy,
  payload preparation and commit. Files measures synchronous readable-file
  resolution inside projection. Chunk measures the synthetic lookup only.
  SQL measures driver cursor executions across writes and reads, excluding
  pool checkout, commit and result consumption outside execute. These timers
  overlap the filter stages. Do not add them or sum independent percentiles.

## Observations

An attempt is an entry into `HistoryStore.append`. Commits come from
SQLAlchemy's `after_commit` event on the dedicated history session factory.
File reads use separate read sessions. The fixture counts successful cursor
executions independently of transactions. The counts below are observations
per filter invocation. They are not performance targets.

| Case | Attempts | Commits | Chunk reads | File resolutions | SQLite statements | PostgreSQL statements |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Identical fresh | 63 | 63 | 1 | 1 | 126 | 129 |
| Shared fresh | 63 | 63 | 20 | 20 | 126 | 186 |
| Distinct fresh | 63 | 63 | 20 | 20 | 126 | 186 |
| Replay of each case | 3 | 3 | 0 | 0 | 6 | 6 |

Each fresh pass stored 40 original items and 20 projected outputs. Replay
reused those references. Both passes wrote a manifest, a context view and
a checkpoint. Each history append executed two statements. In this reading
scope, each PostgreSQL file resolution added three more.

### End-to-end and nested timings (median / p95 ms)

| History | Case | Pre-call | Synthetic first token | Store | SQL | Files | Mock chunk |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite | identical fresh | 328.44 / 516.25 | 328.47 / 516.27 | 249.35 / 413.44 | 30.49 / 50.42 | 0.007 / 0.011 | 0.004 / 0.008 |
| SQLite | identical replay | 23.99 / 45.42 | 24.03 / 45.53 | 15.01 / 25.92 | 1.85 / 4.44 | 0.000 / 0.000 | 0.000 / 0.000 |
| SQLite | shared fresh | 263.97 / 590.14 | 263.99 / 590.19 | 201.43 / 407.60 | 24.47 / 64.80 | 0.051 / 0.120 | 0.044 / 0.108 |
| SQLite | shared replay | 16.39 / 28.35 | 16.42 / 28.43 | 10.08 / 16.91 | 1.20 / 2.59 | 0.000 / 0.000 | 0.000 / 0.000 |
| SQLite | distinct fresh | 310.24 / 553.72 | 310.27 / 553.75 | 225.24 / 416.54 | 28.81 / 60.61 | 0.056 / 0.162 | 0.051 / 0.172 |
| SQLite | distinct replay | 21.58 / 33.48 | 21.63 / 33.51 | 13.09 / 22.86 | 0.86 / 3.78 | 0.000 / 0.000 | 0.000 / 0.000 |
| PostgreSQL | identical fresh | 554.86 / 706.35 | 554.89 / 706.38 | 480.36 / 619.69 | 138.42 / 189.74 | 9.46 / 21.87 | 0.004 / 0.006 |
| PostgreSQL | identical replay | 28.69 / 41.80 | 28.71 / 41.85 | 23.14 / 34.33 | 6.80 / 11.40 | 0.00 / 0.00 | 0.000 / 0.000 |
| PostgreSQL | shared fresh | 676.45 / 1159.50 | 676.50 / 1159.53 | 447.44 / 827.17 | 185.59 / 333.09 | 157.94 / 245.25 | 0.094 / 0.157 |
| PostgreSQL | shared replay | 27.41 / 60.50 | 27.43 / 60.67 | 21.47 / 49.60 | 5.57 / 19.03 | 0.00 / 0.00 | 0.000 / 0.000 |
| PostgreSQL | distinct fresh | 704.58 / 1107.00 | 704.61 / 1107.03 | 474.79 / 721.87 | 183.53 / 317.02 | 140.00 / 330.82 | 0.082 / 0.127 |
| PostgreSQL | distinct replay | 23.62 / 36.01 | 23.64 / 36.04 | 19.55 / 32.38 | 4.58 / 9.41 | 0.00 / 0.00 | 0.000 / 0.000 |

### Filter stages (median / p95 ms)

| History | Case | Capture | Manifest | Projection | Context view | Checkpoint |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| SQLite | identical fresh | 205.02 / 333.33 | 3.28 / 7.58 | 2.17 / 2.90 | 4.47 / 8.01 | 102.89 / 182.87 |
| SQLite | identical replay | 0.47 / 1.20 | 6.98 / 16.50 | 1.14 / 3.08 | 6.01 / 16.38 | 7.47 / 14.83 |
| SQLite | shared fresh | 163.29 / 305.89 | 3.71 / 8.60 | 9.05 / 51.50 | 4.03 / 7.47 | 84.34 / 209.01 |
| SQLite | shared replay | 0.55 / 1.38 | 4.29 / 9.30 | 0.75 / 1.67 | 3.74 / 8.51 | 4.64 / 9.44 |
| SQLite | distinct fresh | 188.32 / 343.10 | 4.97 / 9.50 | 11.49 / 24.95 | 5.24 / 9.51 | 89.55 / 173.07 |
| SQLite | distinct replay | 0.54 / 1.33 | 6.03 / 8.41 | 0.86 / 2.21 | 5.31 / 11.10 | 4.84 / 13.36 |
| PostgreSQL | identical fresh | 335.56 / 458.49 | 8.72 / 14.68 | 11.85 / 23.02 | 8.55 / 16.95 | 162.73 / 337.09 |
| PostgreSQL | identical replay | 0.43 / 1.62 | 8.96 / 16.17 | 0.71 / 1.30 | 7.91 / 15.55 | 8.46 / 15.71 |
| PostgreSQL | shared fresh | 323.04 / 677.50 | 8.79 / 15.80 | 178.03 / 268.26 | 8.61 / 12.42 | 180.28 / 272.91 |
| PostgreSQL | shared replay | 0.42 / 0.63 | 7.90 / 20.13 | 0.72 / 3.07 | 7.79 / 19.99 | 8.01 / 14.25 |
| PostgreSQL | distinct fresh | 334.37 / 512.48 | 6.78 / 17.19 | 157.73 / 371.91 | 7.94 / 13.53 | 155.54 / 253.35 |
| PostgreSQL | distinct replay | 0.43 / 0.93 | 6.96 / 12.52 | 0.70 / 1.46 | 6.69 / 13.43 | 7.79 / 14.51 |

## Follow-up

**Investigate history writes first.** On the fresh shared-chunk PostgreSQL
fixture, synchronous appends took a median 447 ms. SQL execution across
history and file queries took a median 186 ms. Isolate session, commit and
thread costs before estimating a batching benefit. Replay also avoids source
lookups, so the full difference overstates what batching alone could save.

**Measure file reuse within one projection next.** The cache keys on the tool
name and complete output hash. Within one output, repeated fragment and span
references share a lookup. Across distinct outputs the same chunk caused as
many lookups as 20 different chunks. The 20 file resolutions alone took a
median 158 ms in the shared case, versus 9 ms for one in the identical case.
A follow-up should test the lifetime of owner, document, readable-file scope
and generation checks before proposing reuse. Mock chunk timings say nothing
about the cost of real vector-store reads.

These results come from a shared VM with concurrent workloads, small payloads
and one specialist invocation per pair. Scheduling and instrumentation affect
the absolute times, especially the tail. Repeat on an idle host before sizing
a change. The fixture excludes model latency, builder work, live extraction
and multi-checkpoint growth. The historical 62-checkpoint run motivates this
experiment but cannot be extrapolated from it.

## Validation

Using the Symphony variant of `run_isolated` above, both profile cases passed.
The following commands also passed 171 focused unit tests (five dependency
deprecation warnings) and four PostgreSQL tests for concurrent writes,
restart recovery, source issuance, ownership and generation changes.

```bash
run_isolated backend-unit-tests \
  'python -m pytest tests/unit/lib/openai_agents/{test_run_history,test_model_context_view,test_document_references,tools/test_record_evidence}.py -q'
run_isolated backend-persistence-tests \
  'python -m pytest tests/integration/persistence/test_agent_run_history.py tests/integration/persistence/test_document_references.py -q --confcutdir=tests/integration/persistence'
```
