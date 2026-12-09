import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-09-v0.14.1',
  version: '0.14.1',
  date: 'December 9, 2026',
  title: 'Faster Extraction Validation with Background Lookup Prefetch & Reliability Hardening',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11077',
  sections: [
    {
      heading: 'Faster, Lower-Cost Extraction Validation',
      text: 'When enabled, built-in extraction flows now start read-only database lookups in the background while papers are still being extracted, so validators can evaluate pre-fetched results on their first turn and still make the final curation decision.',
      bullets: [
        'While extractors stage candidate records across a paper, the application batches and runs read-only Alliance database, ontology, and literature lookups in the background before validation starts.',
        'Covers all Alliance database-backed validators: genes, alleles, ontology terms (anatomy, life stage, GO, disease, phenotype), controlled vocabularies, data providers, AGMs, literature references, and composite experimental conditions.',
        'Validators still review every candidate against your paper quotes and rules with full model judgment, and live validation calls remain prioritized ahead of background prefetch so interactive runs stay responsive.',
        'Reconsideration and revalidation rounds skip prefetched results so validators can run fresh live lookups when needed, and no saved agents or flows need to be edited or re-saved.',
      ],
    },
    {
      heading: 'Agent Studio & Trace Visibility',
      bullets: [
        'TraceReview now connects pre-seeded validation decisions back to their prefetched database lookup records, making it clear which lookup results grounded each 1-turn validation decision.',
        'Updated Agent Studio guidance so AI Chat accurately explains 1-turn pre-seeded validator runs and where to inspect their prefetched database lookup results in a trace.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Hardened sign-in token refresh validation, batch lease recovery, withheld batch file reporting, and missing document-file diagnostics.',
        'Improved error reporting across streaming WebSocket teardown, supplemental file conversion outages, and TraceReview sibling-session discovery while stripping raw provider error text from run-history failure records.',
      ],
    },
  ],
};

export default entry;
