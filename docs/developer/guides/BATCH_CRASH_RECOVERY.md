# Batch Crash Recovery

Batch execution uses a durable queue/lease policy. Application startup scans for
all `PENDING` batches and `RUNNING` batches whose lease is missing or expired,
then dispatches workers. Every worker must atomically acquire the batch lease;
simultaneous startup scans are safe because only one owner can claim a row.

The lease owner heartbeats while flow execution is active. Its duration and
heartbeat interval are configured by `BATCH_WORKER_LEASE_SECONDS` and
`BATCH_WORKER_HEARTBEAT_SECONDS`. Cancellation and completion clear the lease.
The worker checks committed cancellation immediately before starting a document flow
and every `BATCH_CANCEL_POLL_INTERVAL_SECONDS` (default 1 second) while it runs.
If cancellation interrupts the flow or wins the final document write, the worker
waits for the flow and its threads to exit, closes unfinished review work, and
records the cleanup on the document trace. Saved extraction and decision history
remain available.
Startup recovery processes at most `BATCH_RECOVERY_MAX_CONCURRENCY` batches at
once so a large stale backlog cannot create unbounded flow execution load.
An expired owner cannot heartbeat, persist a document result, update counters,
or complete the batch.

If graceful shutdown starts during handoff replay, the worker finishes the
current handoff, skips further replays and leaves the batch running. It releases
its own lease once so a new worker can reclaim the batch immediately. A lease
held by a replacement worker stays intact. If release fails, recovery waits
for lease expiry.

## Resume policy

- `COMPLETED` and `FAILED` documents are terminal. Recovery preserves their
  artifacts, extraction results, and review-session references and never runs
  their flows again.
- For batches opted into curation, recovery replays a completed document's
  handoff before batch completion only if its committed handoff status is
  `pending` and it has no recorded review session IDs. Adding a handoff node
  to the flow after the checkpoint does not cancel that pending work.
- `PENDING` documents are eligible for execution by the new lease owner.
- `PROCESSING` means the previous process may have performed external side
  effects without reaching its final database commit. Recovery marks that row
  `FAILED` with an interruption reason and does not re-run it.
- A recovered batch completes normally after every document is terminal. The SSE
  endpoint observes the persisted terminal state and emits its existing
  `DOCUMENT_STATUS` and `BATCH_COMPLETE` events even when the original process
  and its in-memory broadcaster no longer exist.

Progress counters are recomputed from the durable document rows in the same
transactions that claim or finalize work. `total_documents` is derived from the
rows as well, so `completed_documents + failed_documents` cannot exceed it and
recovery cannot double-increment progress.

This policy intentionally favors at-most-once document flow execution after an
ambiguous crash. A curator may explicitly start a new batch for an interrupted
document after inspecting any external side effects.
