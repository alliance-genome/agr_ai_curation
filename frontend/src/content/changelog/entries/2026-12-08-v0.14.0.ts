import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-08-v0.14.0',
  version: '0.14.0',
  date: 'December 8, 2026',
  title: 'Send Batch Results to Review & Curate, Smarter Spreadsheets & Supplements, and Validation Updates',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11005',
  sections: [
    {
      heading: 'Send Batch Results to Review & Curate',
      bullets: [
        'Turn on "Also send to Review & Curate" when starting a batch run to prepare curation review sessions automatically alongside your output files—no need to edit the flow first.',
        'For finished batches that have not been handed off yet, send individual papers with "Send to Review & Curate" or prepare all eligible papers at once using "Send to Review & Curate (N)" in the batch header.',
        'When a Review & Curate handoff is skipped or fails (for example, when a paper has no extractable records), inline paper notices and a batch summary banner explain the outcome.',
        'Opening Review & Curate from a batch now filters the Curation Inventory queue via a shareable URL (?flow_run_id=...) with a removable "Batch:" filter chip and preserves your batch queue when stepping between papers in the workspace.',
      ],
    },
    {
      heading: 'Smarter Supplemental Files & Spreadsheets',
      bullets: [
        'Within workbook import limits, multi-sheet spreadsheets are now checked worksheet by worksheet so readable sheets are kept and plain notes list any sheets omitted by those checks.',
        'Supplemental files become readable one by one as they finish processing, with clear warnings in Chat, Flows, Batch, and Review whenever selected supplements are still processing.',
        'When a long supplement import pauses waiting for conversion, the UI shows its paused status clearly and resumes automatically when you return to the tab with an active sign-in.',
        'Uploaded PDFs that you link to an Alliance Bibliography Central (ABC) reference can now pull that paper\'s ABC supplemental files, with a clear confirmation warning before unlinking.',
        'Add Literature and the Documents Library now show file sizes reported by ABC, and unconverted ABC supplements can be requested for conversion directly on demand when conversion requests are enabled.',
      ],
    },
    {
      heading: 'Validation Updates, Better Agent Studio & Quality Fixes',
      bullets: [
        'Built-in validation agents now default to gpt-6.1-terra for lower-cost validation, and cloning validator templates in Agent Studio automatically selects a supported model when needed.',
        'Fixed a single-request validator finalization reliability issue so completed validations do not fail on missing request identifiers.',
        'Updated Agent Studio guidance for v0.14.0 workflows (including inspecting saved batch handoff settings), kept Studio instructions stable across tab switches, fixed the Curation Inventory search placeholder to match supported filters, and refreshed the TraceReview interface.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Upgraded core runtime infrastructure and dependencies: PostgreSQL 16.16, Redis 7.4.12, Langfuse 4.84.0 with SDK 4.18.0 (clearing both OpenTelemetry security advisories), and agr-curation-api-client 0.16.1.',
        'Enforced fail-closed tool policy checks for agent and Studio tool bindings and hardened ABC submission and document-pipeline error handling.',
        'Switched Sentry to error-only reporting over HTTPS while keeping full Langfuse AI tracing intact, plus added pricing-coverage alerts and observability hardening.',
      ],
    },
  ],
};

export default entry;
