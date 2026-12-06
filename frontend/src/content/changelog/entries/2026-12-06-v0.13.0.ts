import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-06-v0.13.0',
  version: '0.13.0',
  date: 'December 6, 2026',
  title: 'Redesigned Workspace, Direct ABC Topic-Tag Submission, Supplement Controls, and Faster Batches',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11002',
  sections: [
    {
      heading: 'Modernized Workspace Across the App',
      bullets: [
        'Curation Review has a cleaner layout with refined typography, direct row-level Accept/Reject controls that complete in a single round trip, and a slide-over inspector drawer for evidence and details.',
        'Chat, the PDF Viewer, Documents & Add Literature, the Curation Inventory queue, and the Batch page have all been streamlined to reduce clutter, give papers and results more space, and keep key actions easy to reach.',
        'Curation Flows run from Chat now surface direct handoff links into Curation Review, format readable evidence quotes in Chat Output, and display clear Positive/Negative labels for topic tags.',
        'You can stay signed in smoothly across sessions thanks to 30-day silent session refresh.',
      ],
    },
    {
      heading: 'Direct ABC Topic-Tag Submission & Multi-MOD Support',
      bullets: [
        'Accepted gene-expression topic tags can now be submitted directly to Alliance Bibliography Central (ABC) from Curation Review, with a confirmation dialog, corpus eligibility checks, and saved submission receipts.',
        'The Gene Expression Topic Tag agent was refined from curator review, is now available across Alliance MOD groups (automatically assigning each proposal to your active MOD group), includes a dedicated curator guide, and can export accepted tags to JSON and TSV.',
      ],
    },
    {
      heading: 'File Reading Controls, Supplements in Batches, and Manual Uploads',
      bullets: [
        'Choose exactly which files of a paper the AI reads using the new Reading menu in Chat and single-paper Curation Flows, or set a Reading scope (All files, Main only, or Supplements) for Batch runs — with the files read recorded in each run.',
        'Manually upload supplemental files to any paper in the Documents Library, download individual paper and supplement files directly, and link or unlink ABC references from the Documents tab.',
        'PDF-converted papers and supplements imported from ABC now use real page-map data for accurate evidence page links and highlights.',
      ],
    },
    {
      heading: 'Configurable Curation Layouts, Faster Batches, and Smoother Reviews',
      bullets: [
        'Configure Curation window row filters and field ordering in Flow Builder (or with Agent Studio), inspect filtered items in the Hidden records dialog, and remove extracted records before curation prep.',
        'Batch runs now process multiple papers in parallel, identifier imports no longer let one slow paper block the rest, stable agent instructions improve prompt caching, and fast quick-check review gating speeds up clean acceptances.',
        'Fixed review and batch bugs including episode closure on record retirement, set-aside counts and reload persistence, batch cancellation stopping in-flight reviews, and batch status stream recovery.',
        'The unused Disease Ontology Agent has been retired (any saved custom agents referencing its retired schema are automatically deactivated on upgrade without data loss).',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Migrated production to AWS Graviton5 (arm64) with multi-arch container images and moved Langfuse blob storage to AWS S3.',
        'Added unified per-paper time and USD cost safety budgets, upgraded PDF.js, pypdf, React Router, Loki, cryptography, and TraceReview dependencies to clear security advisories, and added a frontend Content-Security-Policy header.',
        'Hardened Agent Studio guidance and curator docs for v0.13.0, improved TraceReview performance, and enforced stricter frontend ESLint and TypeScript checks.',
      ],
    },
  ],
};

export default entry;
