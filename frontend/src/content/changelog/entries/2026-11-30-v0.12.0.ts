import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-11-30-v0.12.0',
  version: '0.12.0',
  date: 'November 30, 2026',
  title: 'Supplemental Files, Whole-Section Reading, and Cleaner Curation',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/10927',
  sections: [
    {
      heading: 'Supplemental Files',
      bullets: [
        'Select converted supplemental files in Add Literature to import alongside a paper, or attach additional converted supplements later from the Documents Library using Add files.',
        'Track each supplement\'s progress in the Jobs panel, see how many files belong to each paper in the Documents Library, switch between files in the viewer, and remove supplements when they are no longer needed.',
        'Chat and Agent Flows can read attached supplemental files and cite which file each evidence quote came from. (Batch runs continue to read the main paper file in v0.12.0; supplemental support for batches is planned for v0.13.0.)',
        'Evidence from text-only or page-less files no longer displays a misleading "Page 1" label in the review screen or exports.',
      ],
    },
    {
      heading: 'Linking Papers and Clearer ABC Imports',
      bullets: [
        'Link an uploaded PDF to its Alliance Bibliography Central (ABC) reference so it carries standard reference metadata (with a new curator guide explaining how it works).',
        'Review screens now populate PMID and DOI from ABC cross-references when available.',
        'Looking up a PMID that is not in ABC now reports a clear not-found message instead of a server error, and expired curator logins prompt you to sign in again cleanly.',
      ],
    },
    {
      heading: 'Whole-Section Reading, Review, and Exports',
      bullets: [
        'Agents now read complete document sections with numbered sentences instead of stopping at a 50-chunk limit or re-reading the same passages.',
        'Exports store clean field values without appending "(unresolved)" to the value text, and offer optional columns for the reviewer\'s reasoning and uncertainty.',
        'Fixed review and batch issues where batch curators could not act on papers awaiting review, or where AI review stopped early on a correction it could not apply.',
        'Curation review sessions are now private to each curator, deleting a paper from the Documents Library asks for confirmation first, and flows containing a standalone validator step give clearer save feedback and run guidance.',
      ],
    },
    {
      heading: 'Agent Studio and Interface Fixes',
      bullets: [
        'Updated Agent Studio prompts and guidance to cover supplemental files, whole-section reading, and current tool and budget behavior.',
        'Fixed a Home page layout issue where the workspace could shift upward under the top navigation bar or hide the Audit panel on initial load.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Pinned the Weaviate search engine to 1.31.18 and baked runtime Python packages into backend images so startup no longer downloads packages from PyPI.',
        'Hardened identifier-import cleanup, Weaviate supplement chunk cleanup, and null-character handling across review and validator save paths.',
        'Reduced repeated ABC polling requests during conversion waits and added sharded CI checks for faster validation.',
      ],
    },
  ],
};

export default entry;
