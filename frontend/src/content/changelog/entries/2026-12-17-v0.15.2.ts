import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-17-v0.15.2',
  version: '0.15.2',
  date: 'December 17, 2026',
  title: 'Agent Validated Status Label & Large-Packet Review Batching',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11080',
  sections: [
    {
      heading: 'Review & Curate Status Clarity',
      bullets: [
        'Validator-resolved fields on unaccepted candidates now display "Agent Validated" in both the horizontal grid accessible names and the Evidence/Inspector panel, reserving "Curator validated" for curator overrides, waived fields, and accepted candidates.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Added contiguous record-group batching to the validation-review quick check (bounded by VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS, default 350,000) so very large phenotype packets split cleanly below Gemini Decision 2\'s 262,144-token input limit instead of failing with HTTP 400 INVALID_REQUEST.',
      ],
    },
  ],
};

export default entry;
