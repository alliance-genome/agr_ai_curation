# ABC Literature Conversion Handoff

Status: ALL-359 closeout note for existing ABC Literature paper conversion.

This note defines the boundary between AI Curation, ABC Literature, and PDFX for
Literature-backed imports. It supersedes the earlier blanket read-only language:
AI Curation must not upload unknown PDFs into ABC Literature, but it may request
provider-side conversion for an existing, authorized ABC reference discovered by
PDF MD5 or identifier lookup.

## Responsibility Boundary

ABC Literature owns reference-file conversion for ABC-backed papers. AI
Curation owns local document import, PDF retention/viewing, converted-Markdown
validation, chunking, embeddings, Weaviate storage, durable job state, and
curator-facing progress.

Normal import flows must not call:

- `POST /reference/add/`
- `POST /reference/referencefile/file_upload/`
- merge, bulk upload, or other ABC Literature reference/referencefile mutation
  paths

For an existing authorized ABC source/reference match, AI Curation may call:

```text
GET /reference/referencefile/conversion_request/{curie_or_reference_id}?wait=false&overwrite_tei_md=true
```

The call is provider-side and reference-wide. A PDF MD5 match proves the curator
is dealing with a known source file, but ABC may satisfy the main text from nXML
or another reference-level source rather than from the matched PDF bytes.

## Upload Outcomes

| Upload outcome | AI Curation behavior |
| --- | --- |
| No ABC MD5 match | Keep ordinary local PDF processing available. |
| One authorized ABC MD5 match with canonical Markdown | Retain the PDF for viewer/download, import provider Markdown, and persist ABC provenance. |
| One authorized ABC main-PDF MD5 match without canonical Markdown | Request/poll ABC conversion, then import provider Markdown once main text is available. Do not silently run local PDFX for the known ABC main paper. |
| One authorized ABC supplement MD5 match | Process the exact curator-uploaded supplement with local PDFX. Do not substitute reference-main converted Markdown. |
| Multiple accessible ABC source matches | Stop as ambiguous and ask for a more specific identifier/import path. |
| Source match inaccessible | Stop as access denied (`document_source_access_denied`, HTTP 403). Keep distinct from `no_match` even when an authenticated curator has no authorized groups (ALL-1343), and never fall through to local PDF processing or retry through a service-token bypass. |

This preserves the useful old behavior for genuinely unknown PDFs while avoiding
repeated AI Curation-local extraction for papers ABC already knows about.

## Identifier Outcomes

Identifier import follows the same provider conversion boundary after
resolution:

- Resolve-only is a dry run. It must not request conversion, download bytes,
  create local documents, or enqueue jobs.
- Resolve-and-import may request conversion only after the reference/artifact
  has been resolved and source-PDF-derived access has been applied.
- If canonical Markdown already exists, import it directly and do not request
  conversion.
- Keeping `access_denied` (`document_source_access_denied`) distinct from
  `no_source_artifact` and `reference_not_found` is intentional product
  behavior (ALL-1343) so authenticated curators without an authorized group on
  a restricted paper know to verify group access.

## Conversion Response Mapping

ABC exposes provider conversion state through the `conversion_request` response:

| ABC signal | AI Curation interpretation |
| --- | --- |
| `status=running` without main text | Keep the local durable job running in provider-conversion stage. |
| `status=running` with a normalized `converted_merged_main` class or `per_file_progress[].converted.file_class=converted_merged_main` | Re-list reference files and import the canonical main Markdown if available. The ABC adapter translates its private per-MOD readiness payload into the normalized class signal. |
| `status=converted` with canonical main Markdown | Re-list/download/import provider Markdown. |
| `status=converted` but no canonical main Markdown | Fail locally with a clear missing-main-text message. |
| `status=failed` | If an authorized canonical main Markdown artifact is listed for this paper, import it; otherwise fail locally with aggregate-only ABC failure wording (optional job ID only; never expose other files' names or error text) and log per-file details server-side. |
| `status=not_converted` | Read the listing once after the status response. Import published output if present. Otherwise report the missing conversion and end the wait. |
| `status=no_sources` | Fail locally as no convertible provider source files. |

The ABC adapter owns interpretation of all three main-text readiness signals,
including per-MOD `main_converted=true`. After a ready signal, reusable upload
and import services re-list artifacts and ask the provider to identify and rank
its canonical main Markdown; they do not inspect ABC file-class names.

Artifact availability is a separate normalized contract. Statusless converted
ABC rows are normalized to `AVAILABLE` at the adapter boundary. An explicit
unrecognized status is normalized to `UNKNOWN` and is not import-ready. All
reusable consumers require `AVAILABLE`; they must not reinterpret `UNKNOWN` as
available.

The ABC `job_id` is display/correlation metadata only. AI Curation persists its
own local job state and recovers by re-querying ABC by reference/source
provenance rather than treating the ABC job ID as durable.

## nXML And TEI Rules

AI Curation should prefer existing `_nxml` `converted_merged_main` Markdown when
ABC exposes it. It is the canonical main text even when the curator uploaded a
PDF, because the PDF MD5 match is the source/provenance anchor and the text
artifact can be reference-level.

AI Curation sends `overwrite_tei_md=true`, agreed with the Blue Team on
2026-10-02 (SCRUM-6624). ABC then ignores legacy `_tei` rows when deciding
whether the reference is converted, converts the main nXML or PDF, and deletes
the `_tei` rows after a successful replacement. With `false`, a reference whose
only main text was TEI-derived counted as converted, its main PDF was never
converted, and the import waited for the provider timeout before failing.
While ABC is converting, its progress payload can still list the old `_tei`
row; the adapter does not report that row as ready main text.

The ABC adapter rejects TEI-signaled rows from its canonical-main predicate, so
shared upload and import selection cannot revive them as a unique fallback.

## Provider-Neutral Shape

Core AI Curation code should depend on document-source concepts, not ABC
endpoint names:

- `DocumentSourceProvider.request_conversion(reference, wait=False)` is an
  optional provider capability. Providers supporting conversion waits also implement
  `check_conversion_status(reference)` for read-only checks.
- `SourceConversionResult` carries provider-neutral status values:
  `converted`, `running`, `failed`, `no_sources`, and `not_converted`.
- Provider hooks own conversion readiness, canonical-main identification, and
  main-text ranking. Reusable upload/import code applies only the normalized
  `AVAILABLE` requirement and provider-declared hooks.
- User-visible local job metadata under `metadata.document_source` keeps only
  aggregate `conversion_status` and optional `conversion_job_id` (ALL-1343).
  Because `conversion_request` is reference-wide, `per_file_progress`,
  `converted_classes`, and raw provider `error_message` stay server-side only
  (logged server-side; enforced by `PdfJobResponse` metadata allowlisting and
  scrubbed from historical job/paper/file rows by Alembic revision
  `e1343a1b2c3d`). ABC per-MOD status remains private to the adapter and never
  changes curator-visible progress before this import selects an authorized
  artifact.
- Providers without conversion support can return ready text, PDF-only/source
  artifacts, or no match according to their own capability.

ABC-specific names such as `referencefile_id`, `converted_merged_main`,
`conversion_request`, `_nxml`, and `_tei` stay in the ABC adapter/docs/tests or
sanitized optional provenance.

## Timeout, Retry, And Cancellation

Timeout, polling, retry, and stale recovery are defined in
`import_lifecycle.md`. The important handoff constraints are:

- poll using the request-scoped curator bearer token;
- do not persist or return bearer credentials;
- use `wait=false` in production import flows;
- keep polling bounded by `DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS`;
- poll at `DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS` using `dry_run=true` and the
  artifact listing. This preserves a failed worker's details and observes
  missing job records after redeployment or inline conversion failures;
- stop local work on cancellation when observed;
- do not attempt to cancel ABC conversion, because ABC exposes no cancellation
  contract for this endpoint.

## Validation Contract

Closure for ALL-359 is based on code, docs, unit/fake-provider coverage, and the
existing READY-path smoke evidence. A final live conversion-needed trial is
deferred until the dev-publish smoke, because it requires a safe ABC fixture that
can be allowed to convert without creating unknown Literature references.

Required local coverage:

- ABC client calls `conversion_request` with `wait=false` and
  `overwrite_tei_md=true`.
- Provider converts ABC payloads into `SourceConversionResult`.
- Upload checksum selection requests conversion for known authorized ABC source
  matches without canonical Markdown when a curator token exists.
- Upload checksum selection does not request conversion before curator-token
  availability is known.
- Identifier resolve-only does not request conversion.
- Identifier import can dispatch provider-conversion polling instead of local
  PDFX when the provider reports conversion running.
- Known ABC main source-only cases do not silently fall back to local PDFX;
  checksum-matched supplements deliberately use the exact local upload.

Live/dev-publish evidence should add a safe conversion-needed fixture when one
exists, but that evidence is not required to establish the implementation
contract.
