# ABC Literature Import Lifecycle

Status: ALL-364 closeout note for ABC Literature-backed document imports.

This note maps provider-neutral document-source states and ABC Literature
conversion responses onto AI Curation's durable PDF job lifecycle. The durable
AI Curation job is the source of truth for curator-facing progress; ABC
Literature job IDs are display/correlation metadata only.

See `conversion_handoff.md` for the ALL-359 boundary between ABC-owned
conversion and AI Curation local PDFX behavior.

## Local Job States

AI Curation uses the existing `pdf_processing_jobs` state model:

| Local job status | Meaning for ABC-backed imports |
| --- | --- |
| `pending` | AI Curation accepted the upload/import and queued background work. |
| `running` | AI Curation is checking a provider match, waiting on provider conversion, downloading provider Markdown/PDF, or ingesting converted Markdown. |
| `completed` | AI Curation has imported the selected text, stored chunks/metadata, and retained or cached the PDF for viewer/download. |
| `failed` | AI Curation cannot continue because of access, provider, conversion, download, ingestion, timeout, or configuration failure. |
| `cancel_requested` | The curator requested local job cancellation. |
| `cancelled` | AI Curation local work stopped or stale cancellation was reconciled. |

The local document `processing_status` follows the same terminal semantics:
successful provider import completes the local document; conversion, download,
or ingestion failure marks it failed.

Once converted Markdown ingestion begins, the terminal job metadata includes
timings in `pdf_processing_receipt.stages` for `hierarchy`, `chunking`,
`figure_locator` and `embedding_storage`. Each measured stage records its
outcome, UTC boundaries and duration in milliseconds. The figure stage also
records `batch_count` once batching completes. This counts planned batches
once each, including on a later classifier failure. Zero means there were no
candidates. The total runs from the durable job start to its terminal update,
including conversion waits, artifact downloads and local ingestion.

Figure-reference calls share `FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY` slots
per process (default 4). `FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS` controls
the prompt budget per batch (default 60,000). Vector storage starts after
hierarchy, chunking and all figure batches finish.

## Papers and Files

Every import or upload creates one paper (`pdf_documents`) and its main file
(`pdf_document_files`, role `main`). Per-file provenance from the provider
(source file, PDF and converted artifact ids, MD5, converted-artifact SHA-256,
file class and extension, artifact and import status, access scope and groups)
is stored on the file; the reference id, CURIE and external ids stay on the
paper. Ingestion is split into a per-file part (the file's status, its piece
range reserved from the paper's `next_chunk_index`, its stored and verified
pieces, and its `text_bytes`) and a paper part that runs once when a new
paper's files have all succeeded (the paper's status and completion time, and
the search-index document's status and summed piece count). See
`docs/developer/guides/PAPER_FILES_MIGRATION.md`.

### Adding converted supplements to a paper (KANBAN-1976 / ALL-1460, P7c1)

`POST /weaviate/documents/{document_id}/files` (owner only; a frozen benchmark
paper is not found) adds converted Word and Excel supplements from the paper's
file listing. The body is `{files: [{provider_file_id, md5, converted_md5}]}`
as the listing showed them. The request locks the paper row, then creates the
paper's one active job (`409 import_in_progress` when another is active); `422`
for an empty list, a file chosen twice, or more files than
`DOCUMENT_MAX_FILES_PER_PAPER` allows counting the paper's files. The add then
runs in the background (`supplement_add.add_files_to_paper` for the curator's
add route; an import's supplement stage calls
`supplement_add.add_files_to_paper_with_listing` inside its own job to reuse the
stage's last listing):

- **No conversion request is sent.** Only files ABC has already converted are added.
- **Check phase, nothing written.** On the curator's add route, the paper is
  listed again with the curator's login (`paper_reference_mismatch` stops the
  add). In an import's supplement stage, the add reuses the stage's last listing
  (still enforcing paper ownership, provider/reference match, live paper files,
  and per-file MD5 checks) so it sends only file downloads. Each chosen file, in
  listing order, is left out with a `FileReason` code at the first step it fails:
  `file_not_in_reference`, `already_in_paper`, `file_not_tickable` (no converted
  text), `file_changed_since_listed` (either MD5), `paper_file_limit`; the download
  with the curator's login and `DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES` (`too_large`,
  `source_file_missing`, `source_unavailable`, `source_download_failed`,
  `access_denied`); the checks R1, R2, R4 to R7 (a stored refusal is not
  downloaded again). Before using a stored pass or running the checks, the add compares the
  downloaded converted text with its listed MD5. A mismatch gives `file_changed_since_listed`.
  Verified text proceeds to clean-up (`markdown_invalid`) and the paper total
  `DOCUMENT_PAPER_MAX_TEXT_BYTES` over the ready files' `text_bytes`, main file
  included (`paper_text_limit`; a later smaller file can still fit).
- **Sections by structure, no model** (`pipeline/structural_sections.py`): the
  heading levels decide; with the provider's "first top-level title is the
  file's title" profile, the next level is the section (one per workbook sheet)
  and the one after it the subsection. No figure locators run for a supplement.
- **Write phase.** Rows `pending` (role `supplement`, display mode `text`, no page
  count, tab order after the paper's files), stored Markdown and processed JSON
  per file id (the JSON carries the same section fields as the stored pieces),
  piece ranges and pieces; then every new file becomes `ready` together. The
  paper's search-index piece count is updated and its document-context cache
  cleared. A failure while writing deletes this add's pieces (by range), stored
  files and rows. **The paper's status and completion time never change.**
- The job ends `completed` ("Added N of M files."), `failed` when no file was
  added, on a stop code (`metadata.error_code`), or past
  `DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS`, or `cancelled`. Each file's outcome is
  in `metadata.supplements` (`state` `added` or `left_out`, `reason_code`,
  `measured_value`, `limit_value`, `file_id`).
- **A dead add.** The stale sweep fails its job; its `pending` rows become
  `failed` and the paper is untouched. The next add on the paper first deletes
  those rows' pieces (by range), stored files and rows. Until the sweep, the paper
  takes no other add and cannot be deleted.

## Upload Checksum Preflight

When `DOCUMENT_SOURCE_PROVIDER=abc_literature` and
`DOCUMENT_SOURCE_IMPORT_ENABLED=true`, uploaded PDFs use their MD5 checksum as a
provider preflight before any durable provider-backed import work is queued.

| Provider decision | HTTP/API behavior | Local job behavior |
| --- | --- | --- |
| `no_match` | Continue ordinary local PDF processing for the uploaded file. | Normal local PDF job. |
| `local_pdf_required` for a checksum-matched `file_class=supplement` source | Continue ordinary local PDF processing for the exact uploaded file; do not attach reference-main provenance. | Normal local PDF job. |
| `no_source_artifact` | Stop with `document_source_no_source_artifact`. | No provider job. |
| `access_denied` | Stop with `document_source_access_denied`. | No provider job. |
| `ambiguous_match` | Stop with `document_source_ambiguous_match`. | No provider job. |
| `ready` with converted Markdown | Create document/job and dispatch provider-Markdown ingestion. | `pending` -> `running` -> terminal. |
| `conversion_running` for ABC with authorized source | Create document/job and dispatch provider-conversion polling. | `pending` -> `running` provider conversion. |
| `conversion_failed` | Stop with `document_source_conversion_failed`. | No provider job. |
| `no_converted_text` | Stop with `document_source_no_converted_text`. | No provider job. |

Known ABC main papers without usable converted Markdown do not fall back to
local PDFX extraction. Unknown/no-MD5-match PDFs and checksum-matched
supplements keep the ordinary local PDF path.

Keeping `access_denied` (`document_source_access_denied`, HTTP 403) distinct
from `no_match` is intentional product behavior (ALL-1343), including when an
authenticated curator has no authorized groups on a restricted paper: curators
know to check group access, and restricted checksum uploads never silently fall
through to local PDF processing.

## Identifier Import Preflight

Identifier import resolves a reference, lists provider artifacts, applies
source-PDF-derived access, then follows the same selected-artifact behavior as
upload checksum imports.

Keeping `access_denied` (`document_source_access_denied`) distinct from
`no_source_artifact` (`document_source_no_source_artifact`) and
`reference_not_found` (`document_source_reference_not_found`) is likewise
intentional product behavior (ALL-1343) so authenticated curators without an
authorized group on a restricted paper know to check group access instead of
treating the paper as missing.

Resolve-only requests are dry runs. They must not call ABC
`conversion_request`, create a local PDF job, download bytes, or ingest content.

Resolve-and-import requests may queue provider conversion only when there is an
existing authorized source/reference match and no canonical converted Markdown
is available yet.

## ABC Conversion Mapping

AI Curation may call:

```text
GET /reference/referencefile/conversion_request/{curie_or_reference_id}?wait=false&overwrite_tei_md=true
```

only for an existing authorized ABC match. `overwrite_tei_md=true` (agreed with
the Blue Team on 2026-10-02, SCRUM-6624) makes ABC convert references whose only
main text is legacy TEI-derived Markdown. It must not call Literature upload or
reference creation paths.

Only aggregate ABC conversion response fields are stored and exposed to
curators under PDF job `metadata.document_source` (ALL-1343):

- `conversion_status`
- `conversion_job_id` (when present)

Because ABC's `conversion_request` endpoint is reference-wide and can include
files belonging to other groups, `per_file_progress`, `converted_classes`, and
raw provider `error_message` are logged server-side only and never exposed in
curator-visible `PdfJobResponse.metadata` or failure messages (Alembic revision
`e1343a1b2c3d` scrubs historical rows and copied paper/file error messages).
Curator-visible progress percentage and message during a `running` wait depend
only on aggregate `conversion_status` until this import selects an authorized
main Markdown artifact for the curator.

| ABC status/signal | Local mapping |
| --- | --- |
| `running` without main text | Job `running`, stage `provider_conversion`, progress around 20%, message `ABC Literature conversion running` (no file count, since KANBAN-2191). |
| `running` with a normalized `converted_merged_main` class or `per_file_progress[].converted.file_class=converted_merged_main` | Re-list artifacts with `show_all`; if one canonical non-TEI Markdown artifact is available, continue to provider-Markdown ingestion. The ABC adapter folds its private per-MOD readiness payload into the normalized class signal. |
| `converted` with one canonical non-TEI Markdown artifact | Continue to provider-Markdown ingestion. |
| `converted` but no canonical non-TEI Markdown artifact | Mark failed: `Provider conversion completed without canonical converted Markdown`. |
| `failed` | If an authorized canonical main Markdown artifact is listed for this paper, continue to provider-Markdown ingestion; otherwise mark failed with aggregate wording (`ABC Literature conversion failed` or `ABC Literature conversion failed (job <id>)`) and log per-file details and raw provider `error_message` server-side only. |
| `no_sources` | Mark failed: `Provider conversion found no convertible source files`. |
| Multiple equally preferred canonical Markdown artifacts | Mark failed/ambiguous rather than selecting alphabetically. |

ABC normalizes statusless converted artifacts to `AVAILABLE` while mapping an
explicit unrecognized producer status to `UNKNOWN`. Only normalized
`AVAILABLE` converted Markdown is importable. Checksum, identifier, and upload
execution share this rule and the provider's canonical-main selection hooks;
none of those consumers treats `UNKNOWN` as a ready fallback or embeds
`converted_merged_main` selection logic.

ABC's canonical-main hook also excludes TEI-signaled artifacts before shared
selection. A TEI-only artifact list therefore continues conversion or reports
missing canonical text instead of producing a ready import.

ABC `conversion_job_id` is not durable enough to drive AI Curation recovery.
On restart or replay, AI Curation should re-query by reference and local source
provenance, not by assuming an ABC job ID can be resumed.

## Provider Markdown Ingestion Mapping

Once a converted Markdown artifact is selected:

1. AI Curation downloads the artifact with the request-local curator bearer
   token.
2. It validates and ingests the Markdown through the provider-neutral Markdown
   ingestion path.
3. It updates SQL source-import state and Weaviate document/chunk data.
4. It marks the PDF job completed.

`download_file` authorization failures are terminal for the curator. They must
not be retried with a service-token bypass.

Download failures reach core as provider-neutral errors (all subclasses of
`DocumentSourceError`, so existing handlers still catch them):

| ABC answer | Core error | Meaning |
| --- | --- | --- |
| 403 | `DocumentSourceAccessDenied` | The caller may not read the file. |
| 404 | `DocumentSourceArtifactNotFound` | ABC lists the file but its stored copy is missing; permanent. |
| 502, 503, 504, or a client timeout or transport failure | `DocumentSourceUnavailable` | ABC or its storage could not be reached; may succeed later. |
| Stream longer than the caller's `max_bytes` | `DocumentSourceArtifactTooLarge` (carries the limit) | The download was stopped part way. |
| Any other answer, including 500 | `DocumentSourceError` | Generic download failure. |

The 404 and 502 answers for a missing or unreachable stored file come from ABC
PR 1392 (merged 13 Nov 2026). An ABC deployment without it answers a missing
stored file with an unhandled 500, which stays the generic failure.

`download_artifact(..., max_bytes=N)` streams the raw (identity-encoded) body and
stops once more than `N` bytes have arrived, so an oversized file is never held
in memory. ABC's `download_file` gunzips the stored object before serving it,
so the count is the converted text's own size. Main-paper imports enforce
`DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES` (default 1,000,000, startup-validated
`<= DOCUMENT_PAPER_MAX_TEXT_BYTES`; KANBAN-2187 / ALL-1721) and refuse oversized
papers with `"This paper's converted text is larger than the {limit} limit, so it
could not be imported."` File listing and supplement import (KANBAN-1976) enforce
`DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES` (default 1,000,000).

## Timeouts, Polling, Retry, And Staleness

Configured knobs:

- `DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS`: the main paper's wait interval
  (default 30 seconds). Every poll is one read of ABC's read-only file listing
  (`show_all`), not a conversion request (see "The main paper's wait" below);
  about 121 reads in an hour at 30 seconds. Minimum 5 seconds; an `.env`
  still pinning the old 2 seconds stops the deploy instead of degrading imports.
- `DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT` (default 400; ALL-1678, owner's ruling of
  24 Nov 2026): **our own polling cap**, the most polls one wait may make: the
  listing reads it makes while it waits, plus the main paper's wait's two
  conversion requests. Start-up computes each wait's worst case from its
  settings and refuses any configuration over it, with a named error giving the
  smallest interval that fits: a main paper's wait makes at most
  `ceil(deadline / poll) + 5` (125 at the defaults), a supplement wait at most
  `ceil(wait / listing poll) - 1` (179). Both bounds are derived from the waits'
  loops and proven by tests at the HTTP boundary, which also report how many
  requests a worst-case wait really sends (downloads and full listings
  included). Nothing counts at run time.
  **It is not a protection for ABC's API workers.** ABC's API recycles each
  worker after about 1,000 requests (gunicorn `max_requests`, from all of its
  clients), and an on-demand conversion runs inside the worker that accepted
  it (ABC's `conversion_job_manager.py`), so a recycle ends that conversion.
  What can recycle that worker is the total traffic it receives from everyone,
  which no per-wait number can bound; our downloads, full listings and the
  add's requests are not counted here at all. A deployment on another provider
  sets its own value.
- `DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS`: interval between a supplement
  wait's reads of ABC's read-only file listing (default 60 seconds, minimum 5).
  The supplement wait never re-sends the conversion request. Its listing reads
  count toward `DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT` (above). The dead-wait test for a
  stage in `waiting_for_supplements` uses this interval.
- `DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS`: deadline for one provider
  conversion/import job of a main paper (default 3,600 seconds), covering the
  wait for ABC's conversion and then downloads, hierarchy and figure
  classification, and vector storage. ABC needs about 5 minutes to start its
  extraction machine and allows itself 30 minutes per file; a median main
  conversion from a cold machine takes about 12 minutes. KANBAN-1976 /
  ALL-1460 (P7w) raised it from 600 seconds, which failed such imports.
  **ABC fact this depends on:** the wait is timed from the paper's own
  on-demand request (in a batch, papers run one after another, so a paper may
  start waiting long after its request), and only before that request's
  deadline does it ask ABC once more why the main text has not appeared. ABC
  reports a failed conversion, without converting again, for one hour after the
  failure (`FAILED_JOB_HOLD` in ABC's `conversion_job_manager.py`), and it cannot
  fail before the request. At 3,600 seconds or less, the late request therefore
  falls inside the hour. **Above 3,600 seconds, the late request can make
  ABC start a new conversion job** for a paper that failed early, converting
  its main text and pending supplements again. AI Curation does not check this:
  it is ABC's rule, so an operator raising the deadline must know it.
- `DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS`: individual provider HTTP timeout.
- `DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS`: failed reads of ABC's listing in
  a row after which a wait ends, for both the main paper's wait and the
  supplement wait (default 3, minimum 1; owner, 23 Nov 2026). A good read resets
  the count; a refused login still ends the wait at once.
- `DOCUMENT_SOURCE_DEAD_WAIT_POLLS`: missed polls after which a cancel
  finalizes a provider wait that no task is polling (default 3, minimum 2,
  checked at start-up; see Cancellation).
- `DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES`: largest converted text, in
  downloaded bytes, read for one main paper imported from a provider (default
  1,000,000; startup-validated positive integer `<= DOCUMENT_PAPER_MAX_TEXT_BYTES`).
- `DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES`: largest converted text, in
  downloaded bytes, read for one provider file (default 1,000,000).
- `PDF_JOB_STALE_TIMEOUT_SECONDS`: stale durable-job reconciliation timeout
  when set; otherwise PDF extraction timeout-derived fallback applies.

Once vector storage starts, cancellation waits for chunk verification and metadata
writes to finish before propagating the timeout. Executor threads cannot be stopped
by cancelling their await. Successfully written chunks retain their verified counts;
the cancelled operation marks both Weaviate processing and embedding status failed,
and the provider execution service then marks the SQL document and durable job
failed. The job remains active while writes drain, so the normal active-job guards
continue to block deletion and re-embedding. This drain can extend elapsed time past
the configured deadline; it does not convert a timeout into a successful import.

Existing deployment overrides remain authoritative: a deployment whose `.env`
still sets `DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS=600` or
`DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS=2` (both were written uncommented in
`.env.example` before KANBAN-1976) keeps the old values until the release
changes them. Longer deadlines also delay subsequent papers in sequential
import batches: one request's identifiers run one after another.

While a main paper waits, it stays in progress in the Library and cannot be
deleted, imported again or given files (one active job per paper); the jobs
panel shows ABC's progress message from its last answer (the import's own
request, or the one at the end), which the listing reads do not refresh; it
therefore carries no file count.

### The main paper's wait (KANBAN-2191 / ALL-1725)

Chris's decision of 23 Nov 2026. ABC has no status-only route: its on-demand
`conversion_request` is the only route that reports a conversion's state, and
every call can start a job (a job whose worker exited, or whose state ABC lost,
is started again, converting the main text and the paper's pending supplements).
So:

- **One on-demand request per import.** The import sends it while deciding
  (the identifier import), and the job created for the paper records it
  (`metadata.provider_conversion_requests.on_demand_sent_at`). When the import
  did not need to send it (ABC's listing already showed the main text being
  converted), the wait sends it once at its start and records it first.
- **Then only reads.** The wait reads `show_all` every
  `DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS` and ingests the main text as soon as
  it is listed. A failed read is tried again at the next interval; after
  `DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS` (default 3) failed reads in a row
  the import fails, and a refused login fails it at once.
- **At most one more request, at the end.** When another read would no longer
  fit before the deadline (`DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS` minus one
  poll interval and one request timeout), the wait asks ABC once more, recorded
  first (`end_sent_at`), only to learn why: `failed` fails the import with
  aggregate failure wording (and optional conversion job ID; ABC's raw reason
  and per-file details are logged server-side for operators), `no_sources` as
  today, a main text now listed is ingested, `running` times out at the
  deadline as today. This relies on ABC's one-hour failure hold (see the
  deadline above).
- **A first answer that ends the wait** (nothing to convert, an immediate
  failure) ends it at once, as before.
- **Timed from the paper's own request.** A request's papers run one after
  another, so a later paper may start waiting long after its on-demand request.
  Its wait ends at that request's time plus `DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS`,
  and its end request is sent only while it can be sent and answered before
  then (the current time plus `DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS` is still
  before the deadline, checked again after the request is recorded). A read is
  always made at the start of that window, which is one poll long. Start-up
  refuses a request timeout at or above the deadline minus one poll. The
  timeout message gives the whole seconds actually waited since the request. A paper that starts after its
  deadline is read once (a paper ABC converted meanwhile is imported); if its
  text is not listed it fails with the existing timeout message ("Provider
  conversion exceeded {n} seconds") without asking ABC.
- **Never twice.** Each request is recorded on the job before it is sent, and a
  run of the job reads that record, so neither request is sent again. A backend
  restart ends the wait's task; nothing resumes a started job (the execution's
  replay guard skips any job that is no longer pending), and a cancel or the
  stale sweep ends it.
- **What curators notice.** A paper ABC converts is imported as soon as the
  text is listed, as before. A paper ABC fails is reported at the end of the
  wait (up to the deadline, 60 minutes) with the aggregate failure message and
  optional conversion job ID (operators can inspect ABC's raw failure reason
  and per-file details in server logs), instead of within one poll interval.

Retry policy:

- Re-importing the same identifier returns the existing duplicate document.
  To start a fresh provider import after failure, wait for the job to be terminal,
  delete the failed document through the normal authenticated document API (which
  removes its chunks), then import the identifier again. Do not repair an old
  failed import by only changing its status. This change does not repair historical
  failed documents automatically.
- AI Curation does not do unbounded provider retry loops beyond the local
  polling loop and wall-clock import timeout.
- HTTP/provider/config failures are sanitized and surfaced as provider
  unavailable/misconfigured or job failure.
- A future release/dev trial can collect live conversion-running/failure
  evidence, but it is not required to close the implementation contract.

Stale-job recovery:

- Active stale jobs are reconciled by the existing PDF job service.
- Stale `cancel_requested` becomes `cancelled`.
- Other stale active jobs become `failed` with a stale-inactivity message.
- Every `update_progress` call records activity (`updated_at`), even when the
  provider's answer is unchanged, so a living wait polls itself fresh and is
  never stale.
- One request's imports run one after another, so the jobs behind a long one
  wait `pending`. While a job runs, the execution service records activity on
  the jobs queued behind it in the same request (`touch_pending_jobs`, at the
  poll interval), so the sweep does not fail them before they start.
- A backend restart or deploy ends a wait (the in-process task dies); the job
  stays active until the curator cancels it or the stale sweep fails it. The
  wait is not resumed.

## Cancellation

Cancellation is local to AI Curation. It stops local polling/download/ingestion
when observed (at the next poll, at most one poll interval later) and marks the
local job cancelled.

A job in the polling stage `provider_conversion` whose last recorded activity
is older than `DOCUMENT_SOURCE_DEAD_WAIT_POLLS` (default 3) times the poll
interval plus the provider request timeout (120 seconds at the defaults) has no
task polling it, typically after a backend restart. Cancelling it finalizes it at once: the
job becomes `cancelled`, its paper is reconciled as after any cancelled import
(a new paper becomes failed and can be deleted or imported again; a paper that
was already usable stays usable). Jobs in other stages only get the cancel flag.
If that task was in fact still finishing a poll, it checks before writing and
stops without touching the paper (under the job-row lock for the source-field
write), so nothing lands on a paper imported again meanwhile.

Only the polling stage records activity on every poll; other stages (a local
PDF's extraction, ingestion) record it only when something changes, as before.

AI Curation does not attempt to cancel ABC Literature conversion work. Even when
AI Curation initiated `conversion_request`, the ABC endpoint does not provide a
cancel contract for this flow.

## The Supplement Stage (KANBAN-1976 / ALL-1460, P7b)

An import with chosen supplements runs its main paper exactly as an import
without them, and its import job completes the same way. Only then does the
supplement stage start, under a job of its own kind (`job_kind:
supplement_wait`). Like an add's job, that job never stands for the paper's
processing state: the paper reads `completed` and stays usable (read, chat,
curate, rename, delete) during the wait and after every ending. While the stage
job is active, adding files by hand is refused (one active job per paper). The
stage job is created in stage `waiting_for_supplements`, so a delete ends it
from its first moment, queued or not (`end_supplement_wait_for_delete` cancels
it under the paper's lock), and is refused only during the seconds the stage
writes files. A stage whose job was ended that way writes nothing more and is
never reported as failed, even when the delete makes its listing fail. If the
paper became busy or was deleted the moment it was ready, no stage starts; the
completed import job then carries one `left_out` entry per chosen file with
`paper_busy_when_ready`.

- **Its own task.** The stage runs as its own in-process task (kept referenced;
  it inherits the import's cost and trace context), so the next paper of the
  same request starts at once. At most `DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS`
  (default 10) stages run at once in one process. Others queue in arrival order,
  recording activity at the listing poll interval, so neither the dead-wait
  cancel nor the stale sweep takes them for dead.
- **Before asking anything.** A stage that reaches its turn inside its login's
  reserve (or past the login) asks the provider nothing: every file ends
  `login_expired`. A stage that reaches its turn after its wait limit with a
  valid login makes exactly one read-only listing (no conversion request, no
  polling) and adds the chosen files the provider has already converted; the
  others end `wait_limit_reached`.
- **The wait never asks ABC to convert.** The import's main phase sent ABC's
  on-demand conversion request; the stage never sends it again (Chris, 23 Nov
  2026), because ABC has no status-only route and repeating that request starts
  or restarts a conversion job. If the main phase's last answer was already
  final, the stage classifies the chosen files once from it (so
  `provider_conversion_failed` and `provider_not_converted` can still appear).
  Otherwise it watches ABC's read-only file listing (`show_all`, which only
  reads ABC's database): one read every
  `DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS` (default 60 s) using the reference
  resolved at the stage's start (preserving reference licence rules), recording
  activity at every read. A chosen file counts as converted once a listed
  converted supplement text names it as its source (`parent_artifact_id`); only
  when such a new text appears does the stage build the full per-paper listing
  from that poll's already-fetched rows and resolved reference
  (`file_listing_service.list_files_for_paper_from_artifacts`), sending no
  second `GET /reference` and no second `show_all` — only check downloads of
  unchecked texts (stored checks reused by MD5).
- **Failed files.** ABC's listing does not show a failed conversion, so a file
  ABC fails during the wait stays `waiting` and ends `not_converted_in_time`
  when the wait ends. If ABC loses its job, nothing restarts it and the files
  wait out the limit the same way.
- **When it ends.** At the first of:
  - every chosen file converted;
  - `DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS` (default 10,800 s) after the main
    paper became ready (time spent queued counts);
  - the curator's login expiry minus `DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS`
    (default 900 s);
  - ABC refusing the login (`login_expired`; nothing more is asked, the add
    included);
  - `DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS` (default 3) failed listing reads
    in a row; a failed read is tried again at the next interval and a good one
    resets the count (the converted files still join);
  - a cancel (`import_cancelled`);
  - the job made terminal elsewhere (a dead-wait cancel or a delete): nothing more
    is written then.
- **Then.** The stage (`adding_supplements`) adds the converted files with one
  `add_files_to_paper_with_listing` call reusing the stage's last listing (no
  second `GET /reference` or `show_all`; only converted-text downloads, plus the
  original PDF download per PDF supplement); its checkpoint stops the add when
  the job is cancel-requested or no longer active. An expired login in the add
  ends as `login_expired`, and any other provider error as `source_unavailable`;
  the job completes and no Sentry event is sent.
- **HTTP request budget (ALL-1751).** Measured at the HTTP boundary at the
  shipped defaults (`10,800 s / 60 s`, up to 19 supplements):
  - No conversions (and no extra unchecked, unchosen converted texts on the
    reference): 2 initial (`GET /reference` + `show_all`) + 179 poll reads =
    **181 requests**.
  - Tested full-wait conversion scenarios (179 polls, all 19 chosen supplements
    convert and join, no extra unchecked unchosen texts on the reference and no
    retried check downloads): 2 initial + 179 poll reads + 19 check downloads +
    38 add downloads (19 converted text + 19 original PDF) = **238 requests**
    for 19 PDF supplements (**219** for 19 Office supplements; 236 PDF / 217
    Office after the stage's initial 2-request listing) for group-restricted
    references. Open-access references with queued files after polling send one
    additional pre-add `GET /reference` check (plus one `show_all` only if the
    reference's metadata changed during the wait). These are the tested
    successful scenarios rather than a hard worst-case bound when a reference
    also carries extra unchecked, unchosen converted texts downloaded during
    listing.
  - Alternating read failure: **1 request per interval** instead of 3 (**181**
    at the 60 s default with no conversions, **183** with 1 Office file added or
    **184** with 1 PDF file added; **402** at the 26.94 s cap edge with no
    conversions, **404** with 1 Office file added or **405** with 1 PDF file
    added — down from **539** at defaults and **1,202** at the edge before
    ALL-1751).
- **Progress.** `metadata.supplements` (state from `SupplementState`; reasons from
  `PROVIDER_OBSERVATION_REASONS`, `SUPPLEMENT_STAGE_REASONS` or the add's own
  codes, with the add's measured and limit values) and
  `metadata.supplement_wait_ends_at`. Every entry ends `added` or `left_out`.
- **Restart.** A restart or deploy ends the stage; it is not resumed. The stage
  job stays active until the curator cancels it (finalized at once by the
  dead-wait rule), a delete ends it, or the stale sweep fails it. The paper
  stays completed and usable throughout.
  When the dead-wait cancel or the stale sweep finalizes the stage job, every
  entry of `metadata.supplements` not yet ended is closed in the same
  transaction as `left_out`: `import_cancelled` for a cancel,
  `supplement_stage_failed` for the sweep. Ended entries are kept, so a reader
  never meets an open entry on an ended job.
- **Shutdown.** The backend cancels running stages at shutdown, with the same
  outcome as a restart.
- **Unexpected failure.** If the stage itself fails, every file still open ends as
  `supplement_stage_failed`, the stage job ends failed with a named message ("The
  main paper is ready, but its supplements could not be added.", approved
  wording), and one Sentry event is sent (see `SENTRY_OBSERVABILITY.md`).

**An expired curator login.** The auth dependency carries the validated login's
`exp` (never the token) into the request's user.
- ABC's 401 on the conversion request, the listing, the checksum lookup or a
  download becomes `DocumentSourceLoginExpired`, keeping the text that call
  failed with before. An ordinary import therefore shows what it showed before,
  and sends no Sentry event.
- Only an import with chosen supplements that is queued behind others and whose
  login is inside the add reserve fails before any request to ABC, with the job
  message "Your sign-in expired before this import finished. Sign in again, then
  import the paper again." (proposed wording). An import without supplements is
  never refused for its login.

`supplement_wait_active(session, document_id)` (in `pdf_jobs/service.py`) is true
while a living stage waits for this paper's supplements, whether still queued
(`pending`) or polling (`running`). It uses the dead-wait liveness test; a job
asked to stop, or ended by any route, does not count. The reading outline reads
it.

## Classifying An Answer For Chosen Supplements

`classify_conversion_answer` (`backend/src/lib/document_sources/supplement_wait.py`)
says where each chosen supplement stands after one conversion answer and a
fresh file listing. The supplement stage of an import (KANBAN-1976 P7b) uses it.

- `converted`: the listing has converted text for the file.
- `provider_conversion_failed`: ABC's `per_file_progress` has a `failed` entry
  for the file (matched by `source.referencefile_id`, through the adapter's
  `conversion_file_statuses`), even while the job still runs.
- `waiting`: ABC still answers `running`.
- `provider_not_converted`: ABC's answer is final and the file has neither.

Entries ABC merges in from converted rows without a source id are skipped; the
listing decides those files. ABC's free-text `error` and `error_message` are
never read, so causes ABC states only in words (its group rule, its size limits)
are not known. On ABC's inline Office path a failure names no file (the answer
carries the progress of ABC's most recent job), so such a file is
`provider_not_converted`, not `provider_conversion_failed`.

## Curator-Facing Messages

| Situation | Message/error |
| --- | --- |
| Provider config/auth unavailable | `Document-source lookup is unavailable.` or sanitized health/readiness failure. |
| No MD5 match | Continue local PDF processing; no provider error. |
| Source match inaccessible | `No matching source document is accessible to this curator.` |
| Ambiguous match | `Multiple accessible source documents matched this PDF.` |
| No source artifact | `The document source match did not include an importable source PDF.` |
| No converted Markdown | `The source document does not have converted Markdown available.` |
| Conversion running | `ABC Literature conversion running` (no file count: the wait does not refresh ABC's answer). |
| Conversion completed, locating text | `ABC Literature conversion completed; locating converted Markdown`. |
| Main text ready | `<provider> main text is ready; importing converted Markdown` (published only after this import selects an authorized main Markdown artifact). |
| No convertible sources | `Provider conversion found no convertible source files`. |
| Conversion failed | `ABC Literature conversion failed` (or `ABC Literature conversion failed (job <id>)` when a conversion job ID is present); per-file details and raw provider `error_message` are logged server-side only. |
| Timeout | `Provider conversion exceeded <seconds> seconds` or `Provider Markdown import exceeded <seconds> seconds`. |
| Duplicate import | Existing duplicate document response with existing document ID/date. |
| Partial identifier batch success | Per-identifier result rows; imported/duplicate/error counts summarize the batch. |

Messages should never say that AI Curation uploaded to Literature, created a
Literature reference, or overwrote TEI Markdown.

## Required Test Coverage

The lifecycle is covered by unit/fake tests rather than live Literature tests:

- checksum no match falls back to local PDF processing;
- accessible READY converted Markdown dispatches provider Markdown ingestion;
- pending ABC conversion dispatches provider conversion and does not dispatch
  local PDF processing;
- ABC source-only/no converted text does not silently run local PDFX;
- resolve-only identifier checks do not request conversion;
- provider conversion running/ready/failure/no-sources/timeout mapping;
- per-MOD-only main-text readiness across checksum, identifier, and upload paths;
- statusless ABC normalization and explicit-`UNKNOWN` rejection;
- non-ABC provider-declared canonical Markdown selection;
- terminal `converted` with no canonical non-TEI Markdown fails clearly;
- ambiguous canonical converted Markdown fails/returns ambiguity;
- `download_file`/provider download failures do not bypass through service auth;
- cancellation and stale-job reconciliation use existing PDF job semantics.
