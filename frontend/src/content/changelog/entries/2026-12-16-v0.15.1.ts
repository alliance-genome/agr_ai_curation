import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-16-v0.15.1',
  version: '0.15.1',
  date: 'December 16, 2026',
  title: 'Faster Gemini Validation, ABC Deep Links & Corpus Warnings, and Review & Batch Fixes',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11078',
  sections: [
    {
      heading: 'Faster Validation & Cleaner Allele/Gene Curation',
      bullets: [
        'Added and tuned a Google Gemini Decision 2 validation fast-path across all 30 single-entity validators (Genes, Alleles, Ontologies, Controlled Vocabularies, Data Providers, References, AGMs, and Disease Subjects) to accept clear, unambiguous matches in ~210 ms while continuing to escalate complex or ambiguous cases (such as unverified stock numbers or closest-fit broader ontology terms) to the full validator.',
        'Fixed allele exact-symbol lookup filtering and fuzzy search diagnostics, stopped duplicate unvalidated/resolved allele and gene rows from appearing in Review & Curate, separated supporting reference rows from primary curation rows, and ensured validator findings propagate cleanly during write-back.',
      ],
    },
    {
      heading: 'ABC Deep Links, MOD Corpus Warnings & Curator UX',
      bullets: [
        'Added /open?reference=... deep-link support (for AGRKB IDs, PMIDs, and DOIs) that preserves the target paper across Cognito login so curators can jump straight from ABC search results into AI Curation.',
        'Added non-blocking warnings in Add Literature and during ABC topic-tag submission whenever a reference is not currently in the logged-in curator\'s MOD corpus.',
        'Fixed resuming chats that ran a curation flow so flow output stays visible after navigating away, cleaned up the flow completion card layout and stop-reason labels, added a persistent Feedback button in the top navigation bar, and clarified Add Literature feedback when adding an already-imported paper.',
      ],
    },
    {
      heading: 'Evidence Highlighting, Inspector & Batch Exports',
      bullets: [
        'Clicking an Object row in Review & Curate now opens the inspector with the full rationale and row evidence, multi-fragment PDF quotes highlight accurately across fragments, and evidence removed by supervisor review is reconciled and persisted across navigation.',
        'Fixed Batch Processing direct-export validation (so selected-fields TSV/CSV flows enable "Run Batch" cleanly) and surfaced actionable batch validation errors in the UI instead of silently disabling the button.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Added structured proposed_symbol 0-hit fallback for Gene prefetch, production .env forwarding preflight checks, benchmark worker environment parity, and CI guardrails preventing dropped .env variables in production Compose.',
        'Imported the gemini-decision-2 pricing snapshot in production and verified SENTRY_CONTENT_REDACTION_ENABLED=false so Sentry retains readable diagnostics while always scrubbing credentials.',
      ],
    },
  ],
};

export default entry;
