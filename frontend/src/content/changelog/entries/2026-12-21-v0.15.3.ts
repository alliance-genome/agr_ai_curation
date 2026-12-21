import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-21-v0.15.3',
  version: '0.15.3',
  date: 'December 21, 2026',
  title: 'Flow Lookup Handoff, Agent Studio Tab Continuity & Submission Safeguards',
  releaseUrl: 'https://agr-jira.atlassian.net/projects/KANBAN/versions/11081',
  sections: [
    {
      heading: 'Fixes',
      bullets: [
        'Agent Studio: Switching from Agent Workshop to Flows inside the same Studio chat session no longer fails with a tool-history request error when authoring or validating flows.',
        'Flow Execution: Standalone lookup and validation steps placed immediately after an extraction step (such as Gene GO Annotations) now automatically receive the preceding step\'s saved candidates instead of running empty.',
        'ABC Topic-Tag Submission: Out-of-MOD-corpus and submission warnings are now re-verified right before posting to ABC, prompting a fresh Re-check if a new unconfirmed warning appeared after preview.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Alliance background validation prefetch now derives Xenbase (XB / NCBITaxon:8355) and other MOD provider filters directly from config/groups.yaml instead of dropping Xenbase\'s filter.',
        'Added FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES (default 100), aligned Ortholog Lookup to single-target execution (batchable: false), surfaced saved-artifact input coverage on TraceReview validator receipts, and updated Agent Studio flow-design guidance and catalog metadata to match.',
      ],
    },
  ],
};

export default entry;
