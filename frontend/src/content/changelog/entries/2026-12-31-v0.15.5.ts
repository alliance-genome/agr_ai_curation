import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-31-v0.15.5',
  version: '0.15.5',
  date: 'December 31, 2026',
  title: 'Curation Inventory Preserves Page, Filters, and Scroll Position on Return',
  sections: [
    {
      heading: 'Improvements',
      bullets: [
        'Curation Inventory: Clicking "Back to inventory" (or using the browser Back button) from a curation session now returns you to the same inventory page, page size, sort order, filters, search query, view mode (Sessions or Flow runs, including the expanded flow-run group and its inner page), and scroll position instead of resetting to the top of page 1.',
        'Stepping through sessions with Previous / Next in the workspace preserves your original inventory return target.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Persisted Curation Inventory view state in URL query parameters and a bounded sessionStorage return snapshot keyed by return context, restoring scroll position once inventory and expanded flow-run queries settle.',
      ],
    },
  ],
};

export default entry;
