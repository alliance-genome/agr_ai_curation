# How status reads affect a concurrent stream

**Prioritize a separate offloading experiment for PDF jobs and active batch
lists.** They caused the largest median gaps with active data in both runs.
For PDF jobs, the median gap fell from 23.52 to 7.07 ms in run 1 and from
15.49 to 3.90 ms in run 2. Stream-only medians were 2.33 and 2.41 ms.
Across all four routes and both runs, the injected wait produced median gaps
of 51.91–73.90 ms inline and 4.35–8.45 ms in the worker.

The tradeoff is slower status responses. Median handler wall time rose in
every worker comparison. Gains on the lighter queries varied, and the active
terminal-list p95 gap even rose from 15.13 to 18.23 ms in run 2. Keep polling
and recovery intact. Before shipping, test a synchronous service call that
owns its session in the worker under competing writes and pool pressure.
These small, deliberately overlapping samples on a shared VM cannot establish
production latency, overlap frequency or savings.

## Reproduce locally

From the repository root, run this twice. Each invocation starts a disposable
test stack and tears it down even if pytest fails.

```bash
(
  status_test_stack() { bash scripts/testing/docker-test-compose.sh "$@"; }
  trap 'status_test_stack down -v --remove-orphans' EXIT
  status_test_stack run --rm backend-persistence-tests bash -lc \
    'python -m pytest --confcutdir=tests/integration/persistence tests/integration/persistence/profile_status_reads.py -q -s'
)
```

In Symphony replace the function definition inside the subshell with
`status_test_stack() { bash "${SYMPHONY_BACKEND_TEST_HELPER}" --workspace-dir "$PWD" -- "$@"; }`.
The [benchmark](../../../backend/tests/integration/persistence/profile_status_reads.py)
is outside pytest's default `test_*.py` collection. It has no latency thresholds.

## Workload

The two runs used Linux x86-64, Python 3.11.16 and PostgreSQL 16.16 on a shared
VM. The harness calls the async GET handlers directly with synthetic identity
provisioning. It skips HTTP, middleware, response serialization and providers.

| Handler | GET path |
|---|---|
| `list_pdf_jobs` | `/api/weaviate/pdf-jobs` |
| `list_batches` | `/api/batches?status=active` |
| `get_running_batch_count` | `/api/batches/running-count` |
| `list_terminal_batches` | `/api/batches/terminals` |

- **Idle** owns no jobs or batches. **Active** owns ten running PDF jobs, ten running batches and ten recent completions. Another owner's rows exercise filtering. Each run uses a fresh schema with mapped tables and a minimal flow ID/name table.
- **Delayed** uses the same active data and real queries with one synthetic 40 ms sleep before the first cursor execution. **Lock waits are unavailable** in all cases. The PDF read retains its active-row `FOR UPDATE`. There is no competing writer.
- **Inline** runs on the stream loop. **Worker** uses `asyncio.to_thread` with a separate `asyncio.run` per handler call. This includes dispatch and loop setup. Each session opens, transacts and closes on one thread. The harness checks owned results, ordered delivery of all three SSE frames and zero remaining sessions or checked-out connections. Separate untimed stale jobs verify that each mode commits job and document recovery.

## Measurements

Each trial runs a 2 ms heartbeat and a synthetic chat `StreamingResponse`
with 2 ms between frames. The control omits the status read. After one warm-up
per handler and mode, the harness alternates mode order across 20 repeats.
Each repeat starts one read before the first frame and another in a separate
trial between the first two frames. That gives 960 timed reads and 40
stream-only trials per run.

Cells show **median / nearest-rank p95 in milliseconds**. Wall measures the
handler including session cleanup. SQL sums client-side cursor execution
including database round trips and excluding the injected delay, pool checkout
and ORM conversion. Peak lag is the largest heartbeat overshoot per trial.
These three columns have 40 samples per row where applicable. First measures
stream start to first body send. Gap measures first to second body send.
Each uses the 20 trials targeting that interval.

<details>
<summary>Run 1 by handler and workload</summary>

| Route | Dataset | Mode | Wall | SQL | Peak lag | First | Gap |
|---|---|---|---|---|---|---|---|
| stream | control | — | — | — | 1.08/2.84 | 2.49/4.05 | 2.33/4.23 |
| list_pdf_jobs | idle | inline | 16.83/39.37 | 7.67/12.47 | 15.03/37.82 | 16.57/36.67 | 18.42/39.83 |
| list_pdf_jobs | idle | worker | 19.59/47.84 | 7.80/16.51 | 4.60/9.25 | 6.72/10.21 | 5.58/8.37 |
| list_pdf_jobs | active | inline | 21.92/43.69 | 7.65/15.35 | 20.69/42.03 | 22.98/38.97 | 23.52/44.21 |
| list_pdf_jobs | active | worker | 30.62/53.25 | 10.31/19.31 | 6.09/11.00 | 6.55/9.35 | 7.07/12.85 |
| list_pdf_jobs | delayed | inline | 72.16/92.74 | 11.36/17.48 | 71.19/91.19 | 72.75/86.17 | 73.90/94.39 |
| list_pdf_jobs | delayed | worker | 82.44/112.12 | 12.45/22.96 | 7.50/11.29 | 8.32/15.06 | 8.45/11.62 |
| list_batches | idle | inline | 15.98/40.08 | 5.64/12.97 | 14.21/38.49 | 15.78/38.18 | 19.03/40.50 |
| list_batches | idle | worker | 31.61/49.42 | 9.66/16.84 | 7.23/11.41 | 7.30/13.46 | 7.03/10.91 |
| list_batches | active | inline | 20.57/31.70 | 6.37/10.59 | 18.86/30.08 | 22.25/30.63 | 20.24/32.07 |
| list_batches | active | worker | 24.13/45.78 | 7.65/17.33 | 6.04/9.67 | 6.62/9.86 | 7.28/10.20 |
| list_batches | delayed | inline | 62.64/89.59 | 7.05/14.35 | 60.89/88.09 | 64.22/93.37 | 62.56/81.48 |
| list_batches | delayed | worker | 64.63/112.82 | 6.75/17.53 | 6.60/13.66 | 8.04/12.24 | 7.10/12.12 |
| get_running_batch_count | idle | inline | 11.10/18.99 | 3.49/5.70 | 9.57/17.26 | 10.98/15.23 | 12.58/21.19 |
| get_running_batch_count | idle | worker | 16.96/31.32 | 3.67/8.60 | 6.24/10.99 | 8.12/11.37 | 8.53/12.99 |
| get_running_batch_count | active | inline | 12.07/36.00 | 4.24/9.00 | 10.27/34.26 | 12.93/36.37 | 12.13/31.59 |
| get_running_batch_count | active | worker | 19.62/44.33 | 4.74/12.53 | 7.03/11.98 | 9.24/13.01 | 7.98/13.65 |
| get_running_batch_count | delayed | inline | 56.12/73.00 | 3.57/7.39 | 54.41/71.33 | 54.71/72.96 | 57.75/73.32 |
| get_running_batch_count | delayed | worker | 61.02/76.78 | 3.60/8.48 | 5.84/10.84 | 8.01/11.02 | 7.72/12.88 |
| list_terminal_batches | idle | inline | 10.75/15.10 | 2.94/5.16 | 9.07/13.36 | 11.63/17.33 | 10.95/15.32 |
| list_terminal_batches | idle | worker | 12.76/26.36 | 3.35/7.82 | 4.41/8.44 | 6.52/10.55 | 5.61/10.49 |
| list_terminal_batches | active | inline | 9.72/21.24 | 2.41/7.58 | 7.90/19.55 | 9.97/23.48 | 9.81/20.13 |
| list_terminal_batches | active | worker | 12.15/22.68 | 2.65/6.45 | 3.99/7.93 | 6.13/10.13 | 5.92/9.14 |
| list_terminal_batches | delayed | inline | 51.75/61.33 | 2.37/6.65 | 49.96/60.32 | 51.26/56.43 | 52.28/62.35 |
| list_terminal_batches | delayed | worker | 52.28/61.76 | 2.50/5.65 | 3.98/8.12 | 5.60/9.85 | 4.79/10.44 |

</details>

<details>
<summary>Run 2 by handler and workload</summary>

| Route | Dataset | Mode | Wall | SQL | Peak lag | First | Gap |
|---|---|---|---|---|---|---|---|
| stream | control | — | — | — | 0.76/3.09 | 2.55/4.73 | 2.41/2.94 |
| list_pdf_jobs | idle | inline | 13.61/23.89 | 5.35/9.52 | 11.82/22.15 | 13.90/24.17 | 13.44/24.16 |
| list_pdf_jobs | idle | worker | 16.60/28.33 | 6.31/11.72 | 3.04/8.98 | 3.64/10.12 | 3.90/6.05 |
| list_pdf_jobs | active | inline | 14.15/23.97 | 5.79/11.13 | 12.34/22.27 | 14.35/21.22 | 15.49/29.32 |
| list_pdf_jobs | active | worker | 15.65/34.92 | 5.48/14.96 | 3.16/7.77 | 4.86/9.85 | 3.90/9.00 |
| list_pdf_jobs | delayed | inline | 55.61/73.80 | 6.66/14.11 | 53.75/72.11 | 55.82/74.38 | 55.31/70.88 |
| list_pdf_jobs | delayed | worker | 57.59/80.92 | 6.14/12.60 | 4.16/8.23 | 4.94/9.00 | 4.35/7.11 |
| list_batches | idle | inline | 11.24/16.45 | 4.38/6.48 | 9.46/14.66 | 12.05/16.74 | 11.04/13.88 |
| list_batches | idle | worker | 13.05/15.66 | 4.31/5.98 | 3.54/6.10 | 5.58/8.20 | 5.20/6.76 |
| list_batches | active | inline | 11.76/22.26 | 4.03/8.53 | 10.05/20.52 | 11.77/17.22 | 12.49/22.52 |
| list_batches | active | worker | 14.76/21.30 | 4.97/10.37 | 4.82/6.99 | 5.55/7.22 | 6.15/8.41 |
| list_batches | delayed | inline | 58.68/73.24 | 5.62/14.58 | 56.87/71.65 | 59.74/75.62 | 57.60/71.13 |
| list_batches | delayed | worker | 61.15/90.45 | 7.21/15.71 | 5.93/11.25 | 5.91/9.60 | 6.34/9.65 |
| get_running_batch_count | idle | inline | 10.34/26.79 | 2.47/8.40 | 8.69/25.13 | 11.34/27.27 | 10.13/25.33 |
| get_running_batch_count | idle | worker | 12.26/23.64 | 2.79/7.20 | 4.16/10.64 | 5.63/9.15 | 6.58/12.29 |
| get_running_batch_count | active | inline | 7.04/9.81 | 1.61/2.79 | 5.18/8.93 | 7.77/14.53 | 6.78/9.63 |
| get_running_batch_count | active | worker | 9.26/15.82 | 2.16/4.21 | 3.37/4.98 | 5.28/7.72 | 5.14/6.65 |
| get_running_batch_count | delayed | inline | 52.38/59.77 | 2.30/6.43 | 50.55/57.97 | 53.60/61.61 | 51.91/57.35 |
| get_running_batch_count | delayed | worker | 52.82/61.28 | 2.63/7.56 | 4.37/9.15 | 6.46/9.73 | 6.06/11.17 |
| list_terminal_batches | idle | inline | 13.54/27.26 | 3.93/10.36 | 11.78/25.51 | 13.53/26.94 | 14.69/27.48 |
| list_terminal_batches | idle | worker | 24.76/38.68 | 5.35/12.05 | 7.41/13.56 | 9.61/16.85 | 8.00/15.60 |
| list_terminal_batches | active | inline | 10.70/16.24 | 2.78/6.21 | 8.91/14.38 | 12.89/16.45 | 9.48/15.13 |
| list_terminal_batches | active | worker | 14.00/27.52 | 3.55/8.35 | 4.56/10.64 | 6.23/10.20 | 6.48/18.23 |
| list_terminal_batches | delayed | inline | 54.04/72.64 | 3.12/8.03 | 52.51/70.88 | 55.52/77.19 | 53.94/71.89 |
| list_terminal_batches | delayed | worker | 55.69/75.15 | 3.43/10.45 | 5.30/11.40 | 6.69/13.03 | 6.91/10.38 |

</details>
