import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-16-v0.15.0',
  version: '0.15.0',
  date: 'December 16, 2026',
  title: 'Smarter Review & Curate Pickers, Faster Gemini Document Search & Validation, and ABC Upgrades',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11075',
  sections: [
    {
      heading: 'Review & Curate Table, Live Pickers & Safer Editing',
      bullets: [
        'Review & Curate cells now show human-readable names alongside identifiers (with a configurable "Show ID badges" option), and column headers support sorting and text or value filter popovers (with "Clear filters", "Clear column filters", and "Clear all", and keyboard accept/reject scoped to visible rows).',
        'Added searchable field picker modals directly in Review & Curate: static fixed-choice pickers, live Alliance controlled-vocabulary dropdowns (such as Disease Relation and condition relation types) with server-canonicalized saving, and live typeahead search pickers for ontology terms, genes, alleles, AGMs, and literature references. Selecting a verified option keeps its earlier unresolved finding settled through publication.',
        'Improved concurrent editing and evidence safety: if another session updates the same field, only the competing field is isolated so your other edits keep saving, and you can resolve it explicitly with "Keep my value", "Discard my edit", or "Retry refresh". Single-field evidence replacements now protect quotes shared with other fields, manual record creation separates save success from follow-up refresh errors, and validation rounds stay in sync if you close Details or hit a brief lookup retry.',
      ],
    },
    {
      heading: 'Faster, More Focused Paper Search & Validation',
      bullets: [
        'Document search now scores and filters retrieved passages with Google Gemini Decision 2 against a clear search intent before returning them to extraction and chat agents, cutting irrelevant passages, speeding up paper runs, and using fewer tokens while keeping exact keyword searches unfiltered.',
        'Validation review quick checks also run on Google Gemini Decision 2, and supervisor targeted re-checks now handle short record and decision handles cleanly so follow-up checks run reliably.',
      ],
    },
    {
      heading: 'Curation Window Layouts, Exports & ABC Integration',
      bullets: [
        'Flow Builder Curation Handoff layouts (visible columns, supporting-row hiding, and exact-match hide rules) now work on all built-in domain extractors and custom clones using built-in schemas.',
        'CSV and TSV flow evidence exports now preserve source file names and fragment details alongside quotes, and guided CSV, TSV, and JSON formatters verify that explicitly requested identifiers appear in rendered cells.',
        'Direct Alliance Bibliography Central (ABC) topic-tag submission now sends per-MOD AI Curation tag sources, requires clicking "Re-check" and confirming again if you relink a paper, edit tags after preview, or hit a conflict, and keeps submissions pending if ABC returns an unexpected receipt.',
        'On-demand ABC supplemental file conversion requests are now enabled, manual supplement uploads no longer require machine-reader credentials, and provider supplement PDFs are verified before indexing.',
      ],
    },
    {
      heading: 'Agent Studio & Under The Hood',
      bullets: [
        'Updated Agent Studio guidance for v0.15.0 Review & Curate pickers, sorting and filtering, conflict resolution, ABC confirmation re-checks, CSV/TSV evidence provenance, document search intent phrasing, and validation quick checks, and restored prompt-suggestion email notifications in production.',
        'Hardened batch curation handoffs (toolbar selection scope, transaction ordering, shutdown lease release, and replay after flow edits), sign-in refresh cookie handling, PDF wait recovery, database connection handling during vocabulary lookups, and upgraded agr-curation-api-client to 0.18.0.',
      ],
    },
  ],
};

export default entry;
