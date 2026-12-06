import type { ComponentProps } from 'react'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'

import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import type {
  CurationCandidate,
  CurationReviewSession,
  CurationSubmissionRecord,
} from '@/features/curation/types'
import theme, { createAppTheme, type ThemeMode } from '@/theme'
import WorkspaceDirectSubmitControls from './WorkspaceDirectSubmitControls'

function buildSession(
  overrides: Partial<CurationReviewSession> = {},
): CurationReviewSession {
  return {
    session_id: 'session-tet-1',
    status: 'in_progress',
    adapter: {
      adapter_key: 'topic_entity_tag',
      display_label: 'Topic Entity Tag',
      color_token: 'teal',
      direct_submit_supported: true,
      metadata: {},
    },
    document: {
      document_id: 'document-1',
      files: [singleMainPdfFile({ documentId: 'document-1' })],
      title: 'Topic tag paper',
      reference_curie: 'AGRKB:101000000055784',
      pdf_url: '/api/documents/document-1.pdf',
      viewer_url: '/api/documents/document-1.pdf',
    },
    progress: {
      total_candidates: 1,
      reviewed_candidates: 1,
      pending_candidates: 0,
      accepted_candidates: 1,
      rejected_candidates: 0,
      manual_candidates: 0,
    },
    current_candidate_id: 'candidate-1',
    prepared_at: '2026-05-01T12:00:00Z',
    warnings: [],
    tags: [],
    session_version: 2,
    extraction_results: [],
    latest_submission: null,
    ...overrides,
  }
}

function buildCandidates(updatedAt = '2026-05-01T12:05:00Z'): CurationCandidate[] {
  return [
    {
      candidate_id: 'candidate-1',
      session_id: 'session-tet-1',
      source: 'extracted',
      status: 'accepted',
      order: 0,
      adapter_key: 'topic_entity_tag',
      display_label: 'ATP:0000005',
      draft: {
        draft_id: 'draft-1',
        candidate_id: 'candidate-1',
        adapter_key: 'topic_entity_tag',
        version: 1,
        fields: [],
        created_at: '2026-05-01T12:00:00Z',
        updated_at: updatedAt,
        metadata: {},
      },
      evidence_anchors: [],
      created_at: '2026-05-01T12:00:00Z',
      updated_at: updatedAt,
      metadata: {},
    },
  ]
}

function buildSubmission(
  overrides: Partial<CurationSubmissionRecord> = {},
): CurationSubmissionRecord {
  return {
    submission_id: 'submission-1',
    session_id: 'session-tet-1',
    adapter_key: 'topic_entity_tag',
    mode: 'direct_submit',
    target_key: 'abc_topic_entity_tag_validate',
    status: 'accepted',
    idempotency_key: 'idem-1',
    attempt_state: 'succeeded',
    readiness: [],
    payload: null,
    requested_at: '2026-05-01T12:10:00Z',
    completed_at: '2026-05-01T12:10:02Z',
    external_reference: '5234602',
    response_message: 'Created topic entity tag 5234602 in ABC.',
    validation_errors: [],
    warnings: [],
    submission_state: {
      outcome: 'created',
      topic_entity_tag_id: 5234602,
      reference_curie: 'AGRKB:101000000055784',
      topic: 'ATP:0000005',
      mod_abbreviation: 'ORG1',
    },
    target_result_history: [],
    ...overrides,
  }
}

function renderControls(
  props: Partial<ComponentProps<typeof WorkspaceDirectSubmitControls>> = {},
  mode?: ThemeMode,
) {
  return render(
    <ThemeProvider theme={mode ? createAppTheme(mode) : theme}>
      <WorkspaceDirectSubmitControls
        candidates={buildCandidates()}
        onOpenSubmit={vi.fn()}
        onRetryPending={vi.fn()}
        session={buildSession()}
        {...props}
      />
    </ThemeProvider>,
  )
}

describe('WorkspaceDirectSubmitControls', () => {
  it('renders nothing for adapters without direct submission support', () => {
    const { container } = renderControls({
      session: buildSession({
        adapter: {
          adapter_key: 'gene',
          display_label: 'Gene',
          direct_submit_supported: false,
          metadata: {},
        },
      }),
    })

    expect(container).toBeEmptyDOMElement()
  })

  it('does not infer direct submission from adapter_key alone when direct_submit_supported is false', () => {
    const { container } = renderControls({
      session: buildSession({
        adapter: {
          adapter_key: 'topic_entity_tag',
          display_label: 'Topic Entity Tag',
          direct_submit_supported: false,
          metadata: {},
        },
      }),
    })

    expect(container).toBeEmptyDOMElement()
  })

  it('renders a primary Submit button when direct_submit_supported is true before submission', async () => {
    const user = userEvent.setup()
    const onOpenSubmit = vi.fn()
    renderControls({ onOpenSubmit })

    expect(screen.queryByTestId('workspace-submission-receipt')).not.toBeInTheDocument()
    const submitBtn = screen.getByRole('button', { name: 'Submit' })
    expect(submitBtn).toBeEnabled()

    await user.click(submitBtn)
    expect(onOpenSubmit).toHaveBeenCalledTimes(1)
  })

  it('renders a non-clickable accepted receipt with external_reference and Update submission button', async () => {
    const user = userEvent.setup()
    const onOpenSubmit = vi.fn()
    const acceptedSubmission = buildSubmission()

    renderControls({
      onOpenSubmit,
      session: buildSession({
        status: 'submitted',
        latest_submission: acceptedSubmission,
      }),
    })

    const receipt = screen.getByTestId('workspace-submission-receipt')
    expect(receipt).toHaveAttribute('role', 'status')
    expect(receipt.tagName).not.toBe('BUTTON')
    expect(receipt).toHaveTextContent('Submitted')
    expect(receipt).toHaveTextContent('#5234602')
    expect(receipt).toHaveAttribute('data-submission-status', 'accepted')

    const updateBtn = screen.getByRole('button', { name: 'Update submission' })
    await user.click(updateBtn)
    expect(onOpenSubmit).toHaveBeenCalledTimes(1)
  })

  it('renders a pending confirmation receipt and invokes onRetryPending directly', async () => {
    const user = userEvent.setup()
    const onOpenSubmit = vi.fn()
    const onRetryPending = vi.fn()
    const pendingSubmission = buildSubmission({
      status: 'pending',
      attempt_state: 'unknown',
      completed_at: null,
      external_reference: null,
      response_message: 'Timed out waiting for confirmation; retry to reconcile safely.',
      submission_state: { target_status: 'pending' },
    })

    renderControls({
      onOpenSubmit,
      onRetryPending,
      session: buildSession({ latest_submission: pendingSubmission }),
    })

    const receipt = screen.getByTestId('workspace-submission-receipt')
    expect(receipt).toHaveTextContent('Submission pending confirmation')
    expect(receipt).toHaveAttribute('data-submission-status', 'pending')

    await user.click(screen.getByRole('button', { name: 'Retry submission' }))
    expect(onRetryPending).toHaveBeenCalledWith(pendingSubmission)
    expect(onOpenSubmit).not.toHaveBeenCalled()
  })

  it('renders an error receipt for failed/blocked/conflict submissions and opens preview on retry', async () => {
    const user = userEvent.setup()
    const onOpenSubmit = vi.fn()
    const onRetryPending = vi.fn()
    const failedSubmission = buildSubmission({
      status: 'failed',
      attempt_state: 'failed',
      external_reference: null,
      response_message: 'Downstream target rejected the session.',
    })

    renderControls({
      onOpenSubmit,
      onRetryPending,
      session: buildSession({ latest_submission: failedSubmission }),
    })

    const receipt = screen.getByTestId('workspace-submission-receipt')
    expect(receipt).toHaveTextContent('Submission failed')
    expect(receipt).toHaveAttribute('data-submission-status', 'failed')

    await user.click(screen.getByRole('button', { name: 'Retry submission' }))
    expect(onOpenSubmit).toHaveBeenCalledTimes(1)
    expect(onRetryPending).not.toHaveBeenCalled()
  })

  it.each(['light', 'dark'] as const)('renders cleanly in %s theme mode', (mode) => {
    renderControls(
      {
        session: buildSession({
          status: 'submitted',
          latest_submission: buildSubmission(),
        }),
      },
      mode,
    )

    expect(screen.getByTestId('workspace-submission-receipt')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Update submission' })).toBeVisible()
  })
})
