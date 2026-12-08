# Batch processing

Run a saved flow against a set of papers when you want the same extraction and output settings for each one. Test the flow on a representative paper first; a completed batch does not mean every extracted answer is correct or ready for submission.

## Prepare a compatible flow

Create and save the flow in [Agent Studio → Flows](CURATION_FLOWS.md). It needs a PDF extraction step and at least one supported file output or **Curation Handoff**. A flow with only Chat Output cannot be used for a batch.

A custom extractor can be used when it has the required PDF extraction capability. The batch setup validates the selected saved flow and reports compatibility problems. You do not need an extra General PDF Extraction step before an extractor that already reads papers.

Configure output columns and instructions in the flow before starting. CSV, TSV, and JSON outputs format the flow's collected results. A Curation Handoff uses its supported review destination rather than promising a downloadable file.

## Start a batch

1. Open **Documents** and select the papers using their checkboxes. Wait for processing to finish for papers you have just uploaded.
2. Choose **Start Batch** in the selection bar.
3. Choose which ready files to read for each paper using its **Reading** menu (all ready files are selected by default). Papers with supplements that are still converting, paused, or being added display a warning alongside their ready files so you know which files will not be included yet. You can also apply one of the **Reading scope** shortcuts:
   - **All files** ticks every ready file on each paper.
   - **Main only** ticks only each paper's main PDF.
   - **Supplements** ticks only ready supplement files. Papers with no ready supplements are cleared to **Nothing selected** and will be skipped rather than falling back to the main paper.
4. Select your saved flow in batch setup and review the compatibility result.
5. Optionally turn on **Also send to Review & Curate** if you want completed papers to automatically prepare Review & Curate sessions alongside file outputs. When the selected flow already includes a **Curation Handoff** step, this control stays on and shows an **Included in flow** pill.
6. Use **Change papers** if you need to select different documents.
7. Check the run count in the setup summary (for example, `Running 2 of 3 (1 skipped)`). **Run batch** stays disabled while paper files are loading, if a paper's files fail to load, or if every paper has **Nothing selected**.
8. Choose **Run batch** to begin processing.

## Follow progress

The progress view shows the number processed, each document's status, and a collapsible **Audit Log** drawer with live activity. Updates arrive automatically while the connection is active.

| Status | Meaning |
|--------|---------|
| Pending | Waiting to run |
| Processing | The flow is running for this paper |
| Completed | Processing finished; review its results |
| Skipped | Not run because no files were selected for this paper |
| Failed | Processing encountered an error; read the message for that paper |

Choose **Cancel batch** to stop processing. The current document is marked **Interrupted**. On its next cancellation check, the worker stops the active extraction or review, including any validator or extractor follow-up. Remaining documents stay pending. Completed results and any extraction or review history already saved remain available.

## Review and download results

The completion view summarizes successful, skipped, and failed documents. For file-producing flows, use a completed document's download action or **Download ZIP** for the available results together.

To review extracted records in **Review & Curate** during or after a run:

- Use **Send to Review & Curate (N)** in the header to prepare Review & Curate sessions for all sendable completed papers at once, or click **Send to Review & Curate** on an individual completed paper row.
- Prepared rows display **Open in Review & Curate →** when a single session is ready (opening that session directly), or **Open in Review & Curate** when multiple sessions are ready (opening a menu to choose which session to open).
- Choose **Open Review & Curate Queue (N) →** to open Curation Inventory filtered to that batch (with a **Batch:** filter chip).
- If a paper cannot be sent or is skipped (for example, when extraction finished with zero records or when extracted records quote a file that was later removed), inline row notices and the batch summary explain why.

When filenames were recorded for a run, completed and review-stopped rows display a compact expandable **Read:** summary (for example, `Read: Main paper + 2 supplements`). Click it to view the exact filenames read during the run; `(removed)` marks a file that was no longer ready or available on the paper by the time the result was saved (it does not reflect files removed from your Library later). Skipped rows show a **Skipped** badge and reason and produce no downloadable output.

A completed extraction can report **zero objects**. Its empty outcome is saved, but there are no rows to export and no file is created for that output. This does not establish that the paper contains no relevant findings: review the source text and extraction instructions, particularly if the document has little readable content. A batch with no generated files has **Download ZIP** disabled. A flow that fails to produce its required output without an explicit finalized empty outcome still reports a failure.

Review missing values, evidence associations, and unresolved validation findings before using the files. The output format follows your flow's formatter settings. A spreadsheet export does not establish that the records meet a database's submission requirements.

**Recent Batches** lets you reopen prior work and available results. Returning while a batch is running can resume its progress display. **New batch** returns to setup for another batch.

## Report a problem

Use a document's **three-dot menu (⋮)** for **Provide Feedback** or **Copy Trace ID**. Include the flow, affected document, error or unexpected result, and what you expected instead. This keeps the report connected to the run's available trace information.

## Troubleshooting

**No flows are available.** Create and save a compatible flow first. An unsaved Workshop agent or flow draft cannot be selected as a saved batch flow.

**The selected flow is incompatible.** Read the validation message. Check that it contains a PDF-capable extractor and a supported file output or curation handoff, with valid source connections.

**A paper failed.** Read its error message. Check document processing status and the flow configuration. For a temporary service failure, retry the affected paper rather than repeating an entire successful batch. Report recurring failures with the trace ID.

**Progress appears stuck.** Check your connection and reopen the batch to see its current status before starting another run. If the server still reports it as processing without progress, send feedback to the development team.

**A download fails.** Confirm the flow produced a file for that paper. Try the individual download if ZIP download fails, and check whether the browser blocked downloads.

See [curation flows](CURATION_FLOWS.md) for output settings and [best practices](BEST_PRACTICES.md) for reviewing a trial run.
