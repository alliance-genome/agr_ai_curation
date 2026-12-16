import type { ComponentProps } from 'react'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import theme from '@/theme'
import type {
  CurationCandidate,
  CurationReviewSession,
  CurationSubmissionReadinessBlocker,
  CurationSubmissionPreviewResponse,
  CurationSubmissionRecord,
  SubmissionConfirmationSummary,
  SubmissionMode,
} from '@/features/curation/types'
import SubmissionPreviewDialog from './SubmissionPreviewDialog'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

const serviceMocks = vi.hoisted(() => ({
  fetchSubmissionPreview: vi.fn(),
}))

vi.mock('@/features/curation/services/curationWorkspaceService', () => ({
  fetchSubmissionPreview: serviceMocks.fetchSubmissionPreview,
}))

function buildSession(): CurationReviewSession {
  return {
    session_id: 'session-1',
    status: 'in_progress',
    adapter: {
      adapter_key: 'reference_adapter',
      display_label: 'Reference adapter',
      color_token: 'green',
      metadata: {},
    },
    document: {
      document_id: 'document-1',
      files: [singleMainPdfFile({ documentId: 'document-1' })],
      title: 'Submission-ready paper',
      pdf_url: '/api/documents/document-1.pdf',
      viewer_url: '/api/documents/document-1.pdf',
    },
    progress: {
      total_candidates: 2,
      reviewed_candidates: 1,
      pending_candidates: 1,
      accepted_candidates: 1,
      rejected_candidates: 0,
      manual_candidates: 0,
    },
    current_candidate_id: 'candidate-ready',
    prepared_at: '2026-03-20T12:00:00Z',
    warnings: [],
    tags: [],
    session_version: 2,
    extraction_results: [],
  }
}

function buildCandidates(): CurationCandidate[] {
  return [
    {
      candidate_id: 'candidate-ready',
      session_id: 'session-1',
      source: 'extracted',
      status: 'accepted',
      order: 0,
      adapter_key: 'reference_adapter',
      display_label: 'Accepted candidate',
      draft: {
        draft_id: 'draft-1',
        candidate_id: 'candidate-ready',
        adapter_key: 'reference_adapter',
        version: 1,
        title: 'Accepted draft',
        fields: [],
        created_at: '2026-03-20T12:00:00Z',
        updated_at: '2026-03-20T12:00:00Z',
        metadata: {},
      },
      evidence_anchors: [],
      created_at: '2026-03-20T12:00:00Z',
      updated_at: '2026-03-20T12:00:00Z',
      metadata: {},
    },
    {
      candidate_id: 'candidate-pending',
      session_id: 'session-1',
      source: 'manual',
      status: 'pending',
      order: 1,
      adapter_key: 'reference_adapter',
      display_label: 'Pending candidate',
      draft: {
        draft_id: 'draft-2',
        candidate_id: 'candidate-pending',
        adapter_key: 'reference_adapter',
        version: 1,
        title: 'Pending draft',
        fields: [],
        created_at: '2026-03-20T12:00:00Z',
        updated_at: '2026-03-20T12:00:00Z',
        metadata: {},
      },
      evidence_anchors: [],
      created_at: '2026-03-20T12:00:00Z',
      updated_at: '2026-03-20T12:00:00Z',
      metadata: {},
    },
  ]
}

function buildResponse({
  mode = 'preview',
  readyCandidateIds = ['candidate-ready'],
  invalidCount = 0,
  payloadText = null,
  payloadJson = {
    candidate_count: readyCandidateIds.length,
    candidates: readyCandidateIds,
  },
  filename = null,
  readyCandidateBlockers = [],
  readyCandidateWarnings = [],
  pendingCandidateBlockers = [],
}: {
  mode?: SubmissionMode
  readyCandidateIds?: string[]
  invalidCount?: number
  payloadText?: string | null
  payloadJson?: Record<string, unknown>
  filename?: string | null
  readyCandidateBlockers?: CurationSubmissionReadinessBlocker[]
  readyCandidateWarnings?: string[]
  pendingCandidateBlockers?: CurationSubmissionReadinessBlocker[]
} = {}): CurationSubmissionPreviewResponse {
  return {
    submission: {
      submission_id: 'submission-1',
      session_id: 'session-1',
      adapter_key: 'reference_adapter',
      mode,
      target_key: 'review_export_bundle',
      status: mode === 'export' ? 'export_ready' : 'preview_ready',
      readiness: [
        {
          candidate_id: 'candidate-ready',
          ready: readyCandidateIds.includes('candidate-ready'),
          blocking_reasons: readyCandidateIds.includes('candidate-ready')
            ? []
            : ['Gene symbol is empty or invalid.'],
          warnings: readyCandidateWarnings,
          blockers: readyCandidateBlockers,
        },
        {
          candidate_id: 'candidate-pending',
          ready: readyCandidateIds.includes('candidate-pending'),
          blocking_reasons: readyCandidateIds.includes('candidate-pending')
            ? []
            : ['Candidate is still pending curator review.'],
          warnings: [],
          blockers: pendingCandidateBlockers,
        },
      ],
      payload: {
        mode,
        target_key: 'review_export_bundle',
        adapter_key: 'reference_adapter',
        candidate_ids: readyCandidateIds,
        payload_json: payloadJson,
        payload_text: payloadText,
        filename,
        content_type: payloadText ? 'application/json' : null,
        warnings: readyCandidateIds.length === 0
          ? ['No accepted candidates are ready for submission.']
          : [],
      },
      requested_at: '2026-03-21T12:00:00Z',
      completed_at: '2026-03-21T12:00:01Z',
      validation_errors: [],
      warnings: [],
      submission_state: {},
      target_result_history: [],
    },
    session_validation: {
      snapshot_id: 'snapshot-1',
      scope: 'session',
      session_id: 'session-1',
      adapter_key: 'reference_adapter',
      state: 'completed',
      field_results: {},
      summary: {
        state: 'completed',
        counts: {
          validated: 0,
          ambiguous: 0,
          not_found: 0,
          invalid_format: invalidCount,
          conflict: 0, unresolved: 0,
          skipped: 1,
          overridden: 0,
        },
        warnings: [],
        stale_field_keys: [],
        last_validated_at: '2026-03-21T12:00:00Z',
      },
      requested_at: '2026-03-21T12:00:00Z',
      completed_at: '2026-03-21T12:00:01Z',
      warnings: [],
    },
  }
}

function topicConfirmation(verdict: string, note?: string, reference = 'AGRKB:101000000055784'): SubmissionConfirmationSummary {
  return {
    groups: [
      { fields: [{ label: 'Reference CURIE', value: reference }] },
      {
        fields: [
          { label: 'Topic', value: 'ATP:0000005' },
          { label: 'MOD', value: 'ORG1' },
          { label: 'Verdict', value: verdict },
          ...(note ? [{ label: 'Note', value: note }] : []),
        ],
      },
    ],
  }
}

function renderDialog(
  props: Partial<ComponentProps<typeof SubmissionPreviewDialog>> = {},
) {
  const dialog = (overrides: Partial<ComponentProps<typeof SubmissionPreviewDialog>>) => (
    <ThemeProvider theme={theme}>
      <SubmissionPreviewDialog
        candidates={buildCandidates()}
        onClose={vi.fn()}
        open
        session={buildSession()}
        {...props}
        {...overrides}
      />
    </ThemeProvider>
  )
  const { rerender } = render(dialog({}))
  return (overrides: Partial<ComponentProps<typeof SubmissionPreviewDialog>>) => rerender(dialog(overrides))
}

beforeEach(() => {
  serviceMocks.fetchSubmissionPreview.mockReset()
  vi.restoreAllMocks()
  global.URL.createObjectURL = vi.fn(() => 'blob:submission-preview')
  global.URL.revokeObjectURL = vi.fn()
})

describe('SubmissionPreviewDialog', () => {
  it('loads preview mode with readiness and payload details', async () => {
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(buildResponse())

    renderDialog()

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledWith({
        session_id: 'session-1',
        mode: 'preview',
        include_payload: true,
      })
    })

    expect(screen.getByText('Accepted candidate')).toBeInTheDocument()
    expect(screen.getByText('Pending candidate')).toBeInTheDocument()
    expect(screen.getByText('Inspect the assembled submission payload without side effects.')).toBeInTheDocument()
    expect(screen.getByText(/"candidate_count": 1/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Refresh preview' })).toBeEnabled()
  })

  it('switches to export mode and disables download when no exporter is configured', async () => {
    const user = userEvent.setup()

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(buildResponse({ mode: 'export' }))

    renderDialog()

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Export mode' }))

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith({
        session_id: 'session-1',
        mode: 'export',
        include_payload: true,
      })
    })

    expect(screen.getByText(
      'Inspect the assembled export payload. Download stays disabled until an adapter-owned exporter is configured.',
    )).toBeInTheDocument()
    expect(screen.getByText(
      'No exporter is configured for this adapter yet. You can still inspect the assembled payload below.',
    )).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download bundle' })).toBeDisabled()
    expect(global.URL.createObjectURL).not.toHaveBeenCalled()
  })

  it('downloads an adapter-owned export bundle when the response includes one', async () => {
    const user = userEvent.setup()
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(
        buildResponse({
          mode: 'export',
          readyCandidateIds: ['candidate-ready', 'candidate-pending'],
          payloadText: '{"candidate_count":1}',
          filename: 'submission-export.json',
        }),
      )

    renderDialog()

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Export mode' }))

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith({
        session_id: 'session-1',
        mode: 'export',
        include_payload: true,
      })
    })

    await user.click(screen.getByRole('button', { name: 'Download bundle' }))

    expect(global.URL.createObjectURL).toHaveBeenCalledTimes(1)
    expect(clickSpy).toHaveBeenCalledTimes(1)
    expect(global.URL.revokeObjectURL).toHaveBeenCalledWith('blob:submission-preview')
  })

  it('gates submit mode when no candidates are ready', async () => {
    const user = userEvent.setup()

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(
        buildResponse({
          mode: 'direct_submit',
          readyCandidateIds: [],
          invalidCount: 1,
        }),
      )

    renderDialog()

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Submit mode' }))

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith({
        session_id: 'session-1',
        mode: 'direct_submit',
        include_payload: true,
      })
    })

    expect(screen.getByText(/Session validation summary: 1 invalid/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
  })

  it('displays envelope blockers by object and field with override policy metadata', async () => {
    const blocker: CurationSubmissionReadinessBlocker = {
      envelope_id: 'envelope-1',
      object_id: 'artifact-1',
      field_path: 'artifact.title',
      severity: 'blocker',
      status: 'open',
      code: 'domain_envelope.required_field_missing',
      message: 'Required blocking field is missing: artifact.title.',
      provider_refs: {},
      projection_ref: {
        envelope_revision: 3,
      },
      details: {
        required: true,
        blocking: true,
        curator_override: { allowed: true },
      },
    }
    const revisionBlocker: CurationSubmissionReadinessBlocker = {
      envelope_id: 'envelope-1',
      object_id: 'artifact-1',
      field_path: null,
      severity: 'blocker',
      status: 'stale_revision',
      code: 'domain_envelope.stale_revision',
      message: 'Domain envelope envelope-1 is at revision 4, not expected revision 3.',
      provider_refs: {},
      projection_ref: {},
      details: {
        expected_revision: 3,
        actual_revision: 4,
      },
    }

    serviceMocks.fetchSubmissionPreview.mockResolvedValue(
      buildResponse({
        readyCandidateIds: ['candidate-pending'],
        readyCandidateBlockers: [blocker, revisionBlocker],
        readyCandidateWarnings: [
          'Curator override accepted for blocking field artifact.note.',
        ],
      }),
    )

    renderDialog()

    expect(await screen.findAllByText('Object artifact-1')).toHaveLength(2)
    expect(screen.getByText('Field artifact.title')).toBeInTheDocument()
    expect(screen.getByText('Required')).toBeInTheDocument()
    expect(screen.getByText('Blocking')).toBeInTheDocument()
    expect(screen.getByText('Waiver allowed')).toBeInTheDocument()
    expect(screen.getByText('Revision mismatch')).toBeInTheDocument()
    expect(screen.getByText('Required blocking field is missing: artifact.title.')).toBeInTheDocument()
    expect(screen.getByText(
      'Curator override accepted for blocking field artifact.note.',
    )).toBeInTheDocument()
  })

  it('labels null-target readiness findings as envelope-level', async () => {
    const blocker: CurationSubmissionReadinessBlocker = {
      envelope_id: 'envelope-1',
      object_id: null,
      field_path: null,
      severity: 'blocker',
      status: 'open',
      code: 'domain_envelope.validation_finding_open',
      message: 'Required envelope validation could not be completed.',
      provider_refs: {},
      projection_ref: { envelope_id: 'envelope-1', envelope_revision: 3 },
      details: { finding_id: 'finding-envelope' },
    }
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(
      buildResponse({
        readyCandidateIds: ['candidate-pending'],
        readyCandidateBlockers: [blocker],
      }),
    )

    renderDialog()

    expect(await screen.findByText('Envelope-level')).toBeInTheDocument()
    expect(screen.queryByText('Object session')).not.toBeInTheDocument()
  })

  it('ignores non-canonical frontend override metadata keys', async () => {
    const blocker: CurationSubmissionReadinessBlocker = {
      envelope_id: 'envelope-1',
      object_id: 'artifact-1',
      field_path: 'artifact.title',
      severity: 'blocker',
      status: 'open',
      code: 'domain_envelope.required_field_missing',
      message: 'Required blocking field is missing: artifact.title.',
      provider_refs: {},
      projection_ref: {},
      details: {
        required: true,
        blocking: true,
        allow_curator_override: true,
      },
    }

    serviceMocks.fetchSubmissionPreview.mockResolvedValue(
      buildResponse({
        readyCandidateIds: ['candidate-pending'],
        readyCandidateBlockers: [blocker],
      }),
    )

    renderDialog()

    expect(
      await screen.findByText('Required blocking field is missing: artifact.title.'),
    ).toBeInTheDocument()
    expect(screen.queryByText('Waiver allowed')).not.toBeInTheDocument()
  })

  it('prevents direct submit when any readiness item is blocked', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    const submitResponse = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready'],
      invalidCount: 1,
    })

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(submitResponse)

    renderDialog({
      onSubmit,
    })

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Submit mode' }))

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith({
        session_id: 'session-1',
        mode: 'direct_submit',
        include_payload: true,
      })
    })

    expect(screen.getByText(/Session validation summary: 1 invalid/)).toBeInTheDocument()
    expect(screen.getByText(/Resolve readiness blockers before submission/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()

    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('keeps submit disabled when a ready envelope-backed object has blocking findings', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    const blocker: CurationSubmissionReadinessBlocker = {
      envelope_id: 'envelope-1',
      object_id: 'artifact-1',
      field_path: 'artifact.title',
      severity: 'blocker',
      status: 'open',
      code: 'museum.catalog.title_unverified',
      message: 'Title requires external catalog verification.',
      provider_refs: {},
      projection_ref: {},
      details: {
        validation_metadata: {
          binding_state: 'active',
          required: true,
          blocking: true,
        },
      },
    }

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(
        buildResponse({
          mode: 'direct_submit',
          readyCandidateIds: ['candidate-ready', 'candidate-pending'],
          readyCandidateBlockers: [blocker],
        }),
      )

    renderDialog({
      onSubmit,
    })

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Submit mode' }))

    expect(
      await screen.findByText('Title requires external catalog verification.'),
    ).toBeInTheDocument()
    expect(screen.getByText(/Resolve readiness blockers before submission/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('allows direct submit when every object is ready for the preview-resolved target', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn()
    const submitResponse = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
      invalidCount: 1,
    })

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(submitResponse)

    renderDialog({
      expectedEnvelopeRevisions: {
        'envelope-1': 3,
      },
      onSubmit,
    })

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Submit mode' }))

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith({
        session_id: 'session-1',
        mode: 'direct_submit',
        include_payload: true,
        expected_envelope_revisions: {
          'envelope-1': 3,
        },
      })
    })

    expect(screen.getByText(/Session validation summary: 1 invalid/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeEnabled()

    await user.click(screen.getByRole('button', { name: 'Submit' }))

    expect(onSubmit).toHaveBeenCalledWith(submitResponse)
  })

  it('renders non-Error submit failures with their original details', async () => {
    const user = userEvent.setup()
    const onSubmit = vi.fn().mockRejectedValue({
      code: 'transport_denied',
      message: 'Transport denied by downstream target.',
    })
    const submitResponse = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
    })

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse())
      .mockResolvedValueOnce(submitResponse)

    renderDialog({
      onSubmit,
    })

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    await user.click(screen.getByRole('button', { name: 'Submit mode' }))

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Submit' })).toBeEnabled()
    })

    await user.click(screen.getByRole('button', { name: 'Submit' }))

    expect(
      await screen.findByText(/Transport denied by downstream target/),
    ).toBeInTheDocument()
  })

  it('renders service errors when preview loading fails', async () => {
    serviceMocks.fetchSubmissionPreview.mockRejectedValue(new Error('Preview failed'))

    renderDialog()

    expect(await screen.findByText('Preview failed')).toBeInTheDocument()
  })

  it('keeps generic readiness for an adapter with overlapping raw payload keys', async () => {
    const response = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
      payloadJson: { tags: ['reviewed'], reference_curie: 'catalog-1' },
    })
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(response)

    renderDialog({ initialMode: 'direct_submit', onSubmit: vi.fn() })

    expect(await screen.findByText('2 ready')).toBeInTheDocument()
    expect(screen.getByText('Object readiness')).toBeInTheDocument()
    expect(screen.getByText(/Session validation summary/)).toBeInTheDocument()
    expect(screen.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()
    expect(screen.queryByText('Reference CURIE')).not.toBeInTheDocument()
  })

  it('renders adapter-defined groups and keeps blocked objects visible', async () => {
    const response = buildResponse({ mode: 'direct_submit' })
    response.confirmation_summary = {
      groups: [{ heading: 'Archive entry', fields: [{ label: 'Collection', value: 'Manuscripts' }] }],
      ready_context: 'Catalog verified',
    }
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(response)

    renderDialog({ initialMode: 'direct_submit', onSubmit: vi.fn() })

    const summary = await screen.findByTestId('direct-submit-summary-card')
    expect(summary).toHaveTextContent('Archive entry')
    expect(summary).toHaveTextContent('Collection')
    expect(summary).toHaveTextContent('Manuscripts')
    expect(summary).toHaveTextContent('Blocked')
    expect(screen.getByText('Object readiness')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
  })

  it('opens directly in direct_submit mode with a human-readable topic tag summary card and collapsible raw JSON', async () => {
    const user = userEvent.setup()
    const topicSession: CurationReviewSession = {
      ...buildSession(),
      adapter: {
        adapter_key: 'topic_entity_tag',
        display_label: 'Topic Entity Tag',
        metadata: {},
      },
      document: {
        ...buildSession().document,
        reference_curie: 'AGRKB:101000000055784',
      },
    }
    const topicPayload = {
      schema_version: 1,
      bundle_type: 'alliance_topic_entity_tag_abc_validate',
      adapter_key: 'topic_entity_tag',
      target_key: 'abc_topic_entity_tag_validate',
      session_id: 'session-1',
      reference_curie: 'AGRKB:101000000055784',
      tags: [
        {
          topic: 'ATP:0000005',
          mod_abbreviation: 'ORG1',
          negated: false,
          note: 'Expression data confirmed in Fig 2.',
          rationale: 'Internal rationale must not appear in summary fields.',
        },
      ],
    }
    const previewResponse: CurationSubmissionPreviewResponse = {
      preview_proof: 'proof-1',
      confirmation_summary: {
        ...topicConfirmation('Has data', 'Expression data confirmed in Fig 2.'),
        ready_context: 'In corpus',
      },
      submission: {
        submission_id: 'sub-preview-1',
        session_id: 'session-1',
        adapter_key: 'topic_entity_tag',
        mode: 'direct_submit',
        target_key: 'abc_topic_entity_tag_validate',
        status: 'preview_ready',
        readiness: [
          {
            candidate_id: 'candidate-ready',
            ready: true,
            blocking_reasons: [],
            warnings: [],
            blockers: [],
          },
        ],
        payload: {
          mode: 'direct_submit',
          target_key: 'abc_topic_entity_tag_validate',
          adapter_key: 'topic_entity_tag',
          candidate_ids: ['candidate-ready'],
          payload_json: topicPayload,
          payload_text: JSON.stringify(topicPayload, null, 2),
          content_type: 'application/json',
          warnings: [],
        },
        requested_at: '2026-05-01T12:00:00Z',
        completed_at: '2026-05-01T12:00:01Z',
        response_message: 'Ready to submit topic tag ATP:0000005 (ORG1) for AGRKB:101000000055784.',
        validation_errors: [],
        warnings: [],
        submission_state: {
          preflight_ready: true,
          submission_enabled: true,
          reference_curie: 'AGRKB:101000000055784',
          topic: 'ATP:0000005',
          mod_abbreviation: 'ORG1',
          in_corpus: true,
        },
        target_result_history: [],
      },
      session_validation: null,
    }
    const acceptedRecord: CurationSubmissionRecord = {
      ...previewResponse.submission,
      submission_id: 'sub-exec-1',
      status: 'accepted',
      external_reference: '5234602',
      response_message: 'Created topic entity tag 5234602 in ABC.',
      submission_state: {
        outcome: 'created',
        topic_entity_tag_id: 5234602,
      },
    }
    const onSubmit = vi.fn().mockResolvedValue(acceptedRecord)
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(previewResponse)

    renderDialog({
      initialMode: 'direct_submit',
      onSubmit,
      session: topicSession,
    })

    const summaryCard = await screen.findByTestId('direct-submit-summary-card')
    expect(summaryCard).toHaveTextContent('AGRKB:101000000055784')
    expect(summaryCard).toHaveTextContent('ATP:0000005')
    expect(summaryCard).toHaveTextContent('ORG1')
    expect(summaryCard).toHaveTextContent('Has data')
    expect(summaryCard).toHaveTextContent('In corpus · Ready')
    expect(summaryCard).toHaveTextContent('Expression data confirmed in Fig 2.')
    expect(summaryCard).toHaveTextContent('Submitted under your authenticated login.')
    expect(summaryCard).not.toHaveTextContent('Internal rationale must not appear')

    // Raw JSON starts collapsed and expands on demand.
    expect(screen.queryByTestId('direct-submit-raw-payload')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Show raw payload' }))
    expect(screen.getByTestId('direct-submit-raw-payload')).toHaveTextContent('"bundle_type": "alliance_topic_entity_tag_abc_validate"')

    // Submitting displays the accepted receipt with external_reference and outcome.
    const submitBtn = screen.getByRole('button', { name: 'Submit' })
    expect(submitBtn).toBeEnabled()
    await user.click(submitBtn)

    expect(onSubmit).toHaveBeenCalledWith(previewResponse)
    const receiptAlert = await screen.findByTestId('direct-submit-receipt-alert')
    expect(receiptAlert).toHaveTextContent('Created topic entity tag 5234602 in ABC.')
    expect(receiptAlert).toHaveTextContent('#5234602')
    expect(receiptAlert).toHaveTextContent('Created')
    expect(screen.queryByRole('button', { name: 'Submit' })).not.toBeInTheDocument()
  })

  it('disables Submit and lists corpus/unlinked pre-flight blockers when preview returns validation_errors', async () => {
    const user = userEvent.setup()
    const blockerMessage = 'This paper is not yet in the ORG1 corpus in ABC. Add it to the ORG1 corpus before submitting a topic tag.'
    const blockedPayload = {
      schema_version: 1,
      bundle_type: 'alliance_topic_entity_tag_abc_validate',
      adapter_key: 'topic_entity_tag',
      target_key: 'abc_topic_entity_tag_validate',
      session_id: 'session-1',
      reference_curie: 'AGRKB:101000000055784',
      tags: [{ topic: 'ATP:0000005', mod_abbreviation: 'ORG1', negated: true }],
    }
    const blockedPreview: CurationSubmissionPreviewResponse = {
      confirmation_summary: topicConfirmation('No data (negated)'),
      submission: {
        submission_id: 'sub-blocked-1',
        session_id: 'session-1',
        adapter_key: 'topic_entity_tag',
        mode: 'direct_submit',
        target_key: 'abc_topic_entity_tag_validate',
        status: 'validation_errors',
        readiness: [
          {
            candidate_id: 'candidate-ready',
            ready: true,
            blocking_reasons: [],
            warnings: [],
            blockers: [],
          },
        ],
        payload: {
          mode: 'direct_submit',
          target_key: 'abc_topic_entity_tag_validate',
          adapter_key: 'topic_entity_tag',
          candidate_ids: ['candidate-ready'],
          payload_json: blockedPayload,
          payload_text: JSON.stringify(blockedPayload, null, 2),
          content_type: 'application/json',
          warnings: [],
        },
        requested_at: '2026-05-01T12:00:00Z',
        completed_at: '2026-05-01T12:00:01Z',
        response_message: blockerMessage,
        validation_errors: [blockerMessage],
        warnings: [],
        submission_state: {
          preflight_ready: false,
          submission_enabled: true,
          in_corpus: false,
          corpus_check_status: 'not_in_corpus',
        },
        target_result_history: [],
      },
      session_validation: null,
    }
    const readyPreview: CurationSubmissionPreviewResponse = {
      preview_proof: 'proof-1',
      ...blockedPreview,
      confirmation_summary: { ...topicConfirmation('No data (negated)'), ready_context: 'In corpus' },
      submission: {
        ...blockedPreview.submission,
        status: 'preview_ready',
        validation_errors: [],
        response_message: 'Ready to submit.',
        submission_state: {
          preflight_ready: true,
          submission_enabled: true,
          in_corpus: true,
        },
      },
    }
    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(blockedPreview)
      .mockResolvedValueOnce(readyPreview)

    renderDialog({
      initialMode: 'direct_submit',
      onSubmit: vi.fn(),
    })

    const alert = await screen.findByTestId('direct-submit-preflight-alert')
    expect(alert).toHaveTextContent(blockerMessage)
    expect(screen.getByTestId('direct-submit-summary-card')).toHaveTextContent('No data (negated)')
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Re-check' }))
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Submit' })).toBeEnabled()
    })
  })

  it('exposes immediate Retry when direct submit returns pending and updates to accepted receipt on reconcile', async () => {
    const user = userEvent.setup()
    const readyPreview = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
    })
    const pendingRecord: CurationSubmissionRecord = {
      ...readyPreview.submission,
      submission_id: 'sub-pending-1',
      adapter_key: 'topic_entity_tag',
      target_key: 'abc_topic_entity_tag_validate',
      status: 'pending',
      attempt_state: 'unknown',
      external_reference: null,
      response_message: 'Timed out waiting for confirmation; retry to reconcile safely.',
    }
    const reconciledRecord: CurationSubmissionRecord = {
      ...pendingRecord,
      status: 'accepted',
      attempt_state: 'succeeded',
      external_reference: '991122',
      response_message: 'Topic entity tag 991122 is already up to date (unchanged).',
      submission_state: { outcome: 'unchanged', topic_entity_tag_id: 991122 },
    }
    let resolveSubmit!: (record: CurationSubmissionRecord) => void
    const onSubmit = vi.fn(() => new Promise<CurationSubmissionRecord>((resolve) => {
      resolveSubmit = resolve
    }))
    const onRetry = vi.fn().mockResolvedValue(reconciledRecord)
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(readyPreview)

    const rerenderDialog = renderDialog({
      initialMode: 'direct_submit',
      onSubmit,
      onRetry,
    })

    await user.click(await screen.findByRole('button', { name: 'Submit' }))
    rerenderDialog({ referenceChangeCount: 1 })
    await act(async () => resolveSubmit(pendingRecord))

    const pendingAlert = await screen.findByTestId('direct-submit-pending-alert')
    expect(pendingAlert).toHaveTextContent('Timed out waiting for confirmation')
    expect(screen.queryByRole('button', { name: 'Re-check' })).not.toBeInTheDocument()
    expect(onRetry).not.toHaveBeenCalled()
    expect(onSubmit).toHaveBeenCalledTimes(1)

    const retryBtn = screen.getByRole('button', { name: 'Retry submission' })
    await user.click(retryBtn)

    expect(onRetry).toHaveBeenCalledWith(pendingRecord)
    const receiptAlert = await screen.findByTestId('direct-submit-receipt-alert')
    expect(receiptAlert).toHaveTextContent('#991122')
    expect(receiptAlert).toHaveTextContent('Unchanged')
  })

  it('discards a relinked confirmation when an in-flight submit fails preflight', async () => {
    const user = userEvent.setup()
    const session = buildSession()
    session.document.reference_curie = 'AGRKB:101000000055784'
    const relinked = structuredClone(session)
    relinked.document.reference_curie = 'AGRKB:101000000055785'
    const preview = {
      ...buildResponse({ mode: 'direct_submit', readyCandidateIds: ['candidate-ready', 'candidate-pending'] }),
      confirmation_summary: topicConfirmation('Has data', 'Reviewed note', session.document.reference_curie),
      preview_proof: 'proof-1',
    }
    const fresh = {
      ...preview,
      submission: { ...preview.submission, submission_id: 'submission-2' },
      confirmation_summary: topicConfirmation('Has data', 'Reviewed note', relinked.document.reference_curie),
      preview_proof: 'proof-2',
    }
    serviceMocks.fetchSubmissionPreview.mockResolvedValueOnce(preview).mockResolvedValueOnce(fresh)
    let rejectSubmit!: (error: Error) => void
    const onSubmit = vi.fn().mockImplementationOnce(() => new Promise((_, reject) => {
      rejectSubmit = reject
    }))
    const rerenderDialog = renderDialog({ initialMode: 'direct_submit', session, onSubmit })
    await screen.findByText(session.document.reference_curie)
    await user.click(screen.getByRole('button', { name: 'Submit' }))
    rerenderDialog({ session: relinked, referenceChangeCount: 1 })
    await act(async () => rejectSubmit(Object.assign(new Error('Preflight failed'), {
      status: 400, validationErrors: ['Link an eligible reference.'],
    })))
    const alert = screen.getByTestId('submission-dialog-error-alert')
    expect(alert).toHaveTextContent(/re-check/i)
    expect(alert).toHaveTextContent('Link an eligible reference.')
    expect(screen.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: 'Re-check' }))
    await screen.findByText(relinked.document.reference_curie)
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith(preview)
    await user.click(screen.getByRole('button', { name: 'Submit' }))
    expect(onSubmit).toHaveBeenLastCalledWith(fresh)
  })

  it('clears confirmation and preserves recovery instructions for other 409 conflicts', async () => {
    const user = userEvent.setup()
    serviceMocks.fetchSubmissionPreview.mockResolvedValue({
      ...buildResponse({ mode: 'direct_submit', readyCandidateIds: ['candidate-ready', 'candidate-pending'] }),
      confirmation_summary: topicConfirmation('Has data', 'Old note'),
    })
    const onSubmit = vi.fn().mockRejectedValue(Object.assign(new Error('Restore retired records before validation'), {
      status: 409, code: null, validationErrors: ['The selected record was retired.'],
    }))
    renderDialog({ initialMode: 'direct_submit', onSubmit })
    await screen.findByText('Old note')
    await user.click(screen.getByRole('button', { name: 'Submit' }))
    const alert = await screen.findByTestId('submission-dialog-error-alert')
    expect(alert).toHaveTextContent('Restore retired records before validation')
    expect(alert).toHaveTextContent('The selected record was retired.')
    expect(alert).not.toHaveTextContent(/preview is no longer current/i)
    expect(screen.queryByText('Old note')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Re-check' })).toBeEnabled()
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    expect(onSubmit).toHaveBeenCalledTimes(1)
  })

  it('discards a stale confirmation after a 409 and waits for an explicit re-check and submit', async () => {
    const user = userEvent.setup()
    const preview = {
      ...buildResponse({ mode: 'direct_submit', readyCandidateIds: ['candidate-ready', 'candidate-pending'] }),
      confirmation_summary: topicConfirmation('Has data', 'Old note'),
      preview_proof: 'proof-1',
    }
    const fresh = {
      ...preview,
      submission: { ...preview.submission, submission_id: 'submission-2' },
      confirmation_summary: topicConfirmation('Has data', 'Edited note'),
      preview_proof: 'proof-2',
    }
    serviceMocks.fetchSubmissionPreview.mockResolvedValueOnce(preview).mockResolvedValueOnce(fresh)
    const onSubmit = vi.fn().mockRejectedValueOnce(Object.assign(new Error('Conflict'), {
      status: 409, code: 'submission_preview_conflict',
    }))
    renderDialog({ initialMode: 'direct_submit', onSubmit })
    await screen.findByText('Old note')
    const submit = screen.getByRole('button', { name: 'Submit' })
    await user.click(submit)
    expect(await screen.findByTestId('submission-dialog-error-alert')).toHaveTextContent(/re-check/i)
    expect(screen.queryByText('Old note')).not.toBeInTheDocument()
    expect(submit).toBeDisabled()
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: 'Re-check' }))
    await screen.findByText('Edited note')
    expect(onSubmit).toHaveBeenCalledTimes(1)
    await user.click(submit)
    expect(onSubmit).toHaveBeenLastCalledWith(fresh)
  })

  it('invalidates a preview when only the draft version changes', async () => {
    const candidates = buildCandidates()
    const session = buildSession()
    const onSubmit = vi.fn()
    const dialog = () => (
      <ThemeProvider theme={theme}>
        <SubmissionPreviewDialog open session={session} candidates={candidates}
          initialMode="direct_submit" onClose={vi.fn()} onSubmit={onSubmit} />
      </ThemeProvider>
    )
    serviceMocks.fetchSubmissionPreview.mockResolvedValue({
      ...buildResponse({ mode: 'direct_submit', readyCandidateIds: ['candidate-ready', 'candidate-pending'] }),
      confirmation_summary: topicConfirmation('Has data', 'Old note'),
      preview_proof: 'proof-1',
    })
    const { rerender } = render(dialog())
    await screen.findByText('Old note')
    candidates[0].draft.version += 1
    rerender(dialog())
    expect(screen.queryByText('Old note')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('renders structured HTTP 400 validation_errors cleanly without [object Object]', async () => {
    const user = userEvent.setup()
    const readyPreview = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
    })
    const structuredError = Object.assign(
      new Error('This paper is marked outside the ORG1 corpus.'),
      {
        status: 400,
        code: null,
        validationErrors: [
          'This paper is marked outside the ORG1 corpus.',
          'Move it into the ORG1 corpus before submitting.',
        ],
      },
    )
    const onSubmit = vi.fn().mockRejectedValue(structuredError)
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(readyPreview)

    renderDialog({
      initialMode: 'direct_submit',
      onSubmit,
    })

    await user.click(await screen.findByRole('button', { name: 'Submit' }))

    const errorAlert = await screen.findByTestId('submission-dialog-error-alert')
    expect(errorAlert).toHaveTextContent('This paper is marked outside the ORG1 corpus.')
    expect(errorAlert).toHaveTextContent('Move it into the ORG1 corpus before submitting.')
    expect(errorAlert).not.toHaveTextContent('[object Object]')
  })

  it('fires only one preview fetch when reopened with a different initialMode and shows loading state on Re-check', async () => {
    const user = userEvent.setup()
    const session = buildSession()
    const candidates = buildCandidates()
    const blockedPayload = {
      schema_version: 1,
      bundle_type: 'alliance_topic_entity_tag_abc_validate',
      adapter_key: 'topic_entity_tag',
      target_key: 'abc_topic_entity_tag_validate',
      session_id: 'session-1',
      reference_curie: 'AGRKB:101000000055784',
      tags: [{ topic: 'ATP:0000005', mod_abbreviation: 'ORG1', negated: false }],
    }
    const blockedDirectPreview: CurationSubmissionPreviewResponse = {
      confirmation_summary: topicConfirmation('Has data'),
      submission: {
        submission_id: 'sub-recheck-1',
        session_id: 'session-1',
        adapter_key: 'topic_entity_tag',
        mode: 'direct_submit',
        target_key: 'abc_topic_entity_tag_validate',
        status: 'validation_errors',
        readiness: [
          {
            candidate_id: 'candidate-ready',
            ready: true,
            blocking_reasons: [],
            warnings: [],
            blockers: [],
          },
        ],
        payload: {
          mode: 'direct_submit',
          target_key: 'abc_topic_entity_tag_validate',
          adapter_key: 'topic_entity_tag',
          candidate_ids: ['candidate-ready'],
          payload_json: blockedPayload,
          payload_text: JSON.stringify(blockedPayload, null, 2),
          content_type: 'application/json',
          warnings: [],
        },
        requested_at: '2026-05-01T12:00:00Z',
        completed_at: '2026-05-01T12:00:01Z',
        response_message: 'Not yet in corpus.',
        validation_errors: ['Not yet in corpus.'],
        warnings: [],
        submission_state: { preflight_ready: false, in_corpus: false },
        target_result_history: [],
      },
      session_validation: null,
    }
    const readyDirectPreview: CurationSubmissionPreviewResponse = {
      preview_proof: 'proof-1',
      ...blockedDirectPreview,
      confirmation_summary: { ...topicConfirmation('Has data'), ready_context: 'In corpus' },
      submission: {
        ...blockedDirectPreview.submission,
        status: 'preview_ready',
        response_message: 'Ready.',
        validation_errors: [],
        submission_state: { preflight_ready: true, in_corpus: true },
      },
    }

    let resolveRecheck!: (value: CurationSubmissionPreviewResponse) => void
    const pendingRecheck = new Promise<CurationSubmissionPreviewResponse>((resolve) => {
      resolveRecheck = resolve
    })

    serviceMocks.fetchSubmissionPreview
      .mockResolvedValueOnce(buildResponse({ mode: 'preview' }))
      .mockResolvedValueOnce(blockedDirectPreview)
      .mockReturnValueOnce(pendingRecheck)

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <SubmissionPreviewDialog
          candidates={candidates}
          initialMode="preview"
          onClose={vi.fn()}
          onSubmit={vi.fn()}
          open
          session={session}
        />
      </ThemeProvider>,
    )

    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    })

    // Close dialog, then reopen directly in direct_submit mode.
    rerender(
      <ThemeProvider theme={theme}>
        <SubmissionPreviewDialog
          candidates={candidates}
          initialMode="preview"
          onClose={vi.fn()}
          onSubmit={vi.fn()}
          open={false}
          session={session}
        />
      </ThemeProvider>,
    )
    serviceMocks.fetchSubmissionPreview.mockClear()

    rerender(
      <ThemeProvider theme={theme}>
        <SubmissionPreviewDialog
          candidates={candidates}
          destinationLabel="FIX"
          initialMode="direct_submit"
          onClose={vi.fn()}
          onSubmit={vi.fn()}
          open
          session={session}
        />
      </ThemeProvider>,
    )

    const summaryCard = await screen.findByTestId('direct-submit-summary-card')
    expect(summaryCard).toHaveTextContent('Submitted under your authenticated FIX login.')
    // Must fire exactly 1 fetch (direct_submit), never a stale preview fetch.
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledWith({
      session_id: 'session-1',
      mode: 'direct_submit',
      include_payload: true,
    })

    // Clicking Re-check clears stale summary and displays loading feedback while pending.
    await user.click(screen.getByRole('button', { name: 'Re-check' }))
    expect(await screen.findByTestId('submission-preview-loading')).toBeInTheDocument()
    expect(screen.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()

    resolveRecheck(readyDirectPreview)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Submit' })).toBeEnabled()
    })
    expect(screen.queryByTestId('submission-preview-loading')).not.toBeInTheDocument()
  })

  it('shows non-blocking pre-flight warnings in direct_submit mode while keeping Submit enabled', async () => {
    const user = userEvent.setup()
    const warningText = (
      'This paper is marked outside the ORG1 scope (currently in: ORG2). '
      + 'Submitting this annotation will move it into the ORG1 scope.'
    )
    const previewResponse = buildResponse({
      mode: 'direct_submit',
      readyCandidateIds: ['candidate-ready', 'candidate-pending'],
    })
    previewResponse.submission.target_key = 'upstream_direct_target'
    previewResponse.submission.warnings = [warningText, `  ${warningText}  `, '']
    previewResponse.submission.submission_state = {
      preflight_ready: true,
      in_corpus: false,
      corpus_check_status: 'outside_corpus',
    }
    previewResponse.confirmation_summary = topicConfirmation('Positive')

    const onSubmit = vi.fn().mockResolvedValue({
      ...previewResponse.submission,
      status: 'accepted',
      external_reference: 'TAG-99',
      response_message: 'Submitted.',
    })
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(previewResponse)

    renderDialog({
      initialMode: 'direct_submit',
      destinationLabel: 'Upstream',
      onSubmit,
    })

    const warningAlert = await screen.findByTestId('direct-submit-preflight-warnings')
    expect(warningAlert).toHaveTextContent('Check before submitting')
    expect(warningAlert).toHaveTextContent(warningText)
    expect(screen.queryByTestId('direct-submit-preflight-alert')).not.toBeInTheDocument()

    const submitButton = screen.getByRole('button', { name: 'Submit' })
    expect(submitButton).toBeEnabled()

    await user.click(submitButton)
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1)
    })
  })
})
