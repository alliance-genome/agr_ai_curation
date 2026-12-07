import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@/test/test-utils'

import type { CurationPrepPreview } from '@/features/curation/services/curationPrepService'
import { retireRecord } from '@/features/curation/services/validationHistoryService'
import PrepScopeConfirmationDialog from './PrepScopeConfirmationDialog'

vi.mock('@/features/curation/services/validationHistoryService', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/curation/services/validationHistoryService')>(),
  retireRecord: vi.fn(),
}))

describe('PrepScopeConfirmationDialog', () => {
  it('shows adapter scope without special-casing reference adapters', () => {
    render(
      <PrepScopeConfirmationDialog
        open={true}
        preview={{
          ready: true,
          summary_text: 'You discussed 4 candidate annotations in reference adapter. Prepare all for curation review?',
          candidate_count: 4,
          unscoped_candidate_count: 0,
          preparable_candidate_count: 4,
          extraction_result_count: 1,
          conversation_message_count: 2,
          adapter_keys: ['reference_adapter'],
          discussed_adapter_keys: ['reference_adapter'],
          blocking_reasons: [],
        }}
        loading={false}
        submitting={false}
        error={null}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    )

    expect(screen.getByText('Adapters')).toBeInTheDocument()
    expect(screen.getByText('Reference Adapter')).toBeInTheDocument()
  })

  it('humanizes visible scope values', () => {
    render(
      <PrepScopeConfirmationDialog
        open={true}
        preview={{
          ready: true,
          summary_text: 'Prepare all for curation review?',
          candidate_count: 2,
          unscoped_candidate_count: 0,
          preparable_candidate_count: 2,
          extraction_result_count: 1,
          conversation_message_count: 2,
          adapter_keys: ['custom_adapter'],
          discussed_adapter_keys: ['custom_adapter'],
          blocking_reasons: [],
        }}
        loading={false}
        submitting={false}
        error={null}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    )

    expect(screen.getByText('Custom Adapter')).toBeInTheDocument()
  })

  it('shows ready vs discussed scope when prep can only prepare a filtered subset', () => {
    render(
      <PrepScopeConfirmationDialog
        open={true}
        preview={{
          ready: true,
          summary_text:
            'You discussed 5 candidate annotations across gene and allele adapters. 2 evidence-verified candidate annotations in gene adapter are ready to prepare for curation review.',
          candidate_count: 5,
          unscoped_candidate_count: 0,
          preparable_candidate_count: 2,
          extraction_result_count: 2,
          conversation_message_count: 2,
          adapter_keys: ['gene'],
          discussed_adapter_keys: ['gene', 'allele'],
          blocking_reasons: [],
        }}
        loading={false}
        submitting={false}
        error={null}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    )

    expect(screen.getByText('Ready candidates')).toBeInTheDocument()
    expect(screen.getByText('Discussed')).toBeInTheDocument()
    expect(screen.getByText('Ready adapters')).toBeInTheDocument()
    expect(screen.getByText('Discussed adapters')).toBeInTheDocument()
    expect(screen.getByText('Gene')).toBeInTheDocument()
    expect(screen.getByText('Gene, Allele')).toBeInTheDocument()
  })

  it('prefers the visible chat message count when provided', () => {
    render(
      <PrepScopeConfirmationDialog
        open={true}
        preview={{
          ready: true,
          summary_text: 'Prepare all for curation review?',
          candidate_count: 2,
          unscoped_candidate_count: 0,
          preparable_candidate_count: 2,
          extraction_result_count: 1,
          conversation_message_count: 2,
          adapter_keys: ['gene'],
          discussed_adapter_keys: ['gene'],
          blocking_reasons: [],
        }}
        visibleConversationMessageCount={5}
        loading={false}
        submitting={false}
        error={null}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    )

    expect(screen.getByText('Messages')).toBeInTheDocument()
    expect(screen.getByText('5')).toBeInTheDocument()
  })

  it('lets a curator remove a blocking pending record before prep and unlocks Start Prep', async () => {
    vi.mocked(retireRecord).mockResolvedValue({ decision: 'retire', retired: true, publication: { ready: true } })

    const blockedPreview: CurationPrepPreview = {
      ready: false,
      summary_text: '1 extracted record is still pending review. Remove any record that does not belong to prepare the remaining records.',
      candidate_count: 3,
      unscoped_candidate_count: 0,
      preparable_candidate_count: 0,
      extraction_result_count: 1,
      conversation_message_count: 4,
      adapter_keys: [],
      discussed_adapter_keys: ['gene'],
      blocking_reasons: [
        '1 extracted record is still pending review. Remove any record that does not belong to prepare the remaining records.',
      ],
      pending_records: [{
        envelope_id: 'env-pre-prep',
        object_id: 'obj-3',
        target_id: 'target-3',
        version: 0,
        review: 'pending',
        label: 'Control mention',
        reason: 'Mentioned as a historical control.',
        adapter_key: 'gene',
      }],
      retired_records: [],
    }

    const unlockedPreview: CurationPrepPreview = {
      ready: true,
      summary_text: 'You discussed 3 candidate annotations in gene adapter. 2 evidence-verified candidate annotations in gene adapter are ready to prepare for curation review.',
      candidate_count: 3,
      unscoped_candidate_count: 0,
      preparable_candidate_count: 2,
      extraction_result_count: 1,
      conversation_message_count: 4,
      adapter_keys: ['gene'],
      discussed_adapter_keys: ['gene'],
      blocking_reasons: [],
      pending_records: [],
      retired_records: [{
        envelope_id: 'env-pre-prep',
        object_id: 'obj-3',
        target_id: 'target-3',
        version: 1,
        reason: 'Not part of this experiment',
        retired_by: 'curator',
        actor: { type: 'curator', id: 'curator-1' },
        original: { fact_id: 'target-3', sha256: 'a' },
        proposal: null,
        retirement: { fact_id: 'ret-1', sha256: 'b' },
      }],
    }

    const onRefreshPreview = vi.fn()

    function Harness() {
      const [preview, setPreview] = useState<CurationPrepPreview>(blockedPreview)
      return (
        <PrepScopeConfirmationDialog
          open={true}
          preview={preview}
          loading={false}
          submitting={false}
          error={null}
          onClose={vi.fn()}
          onConfirm={vi.fn()}
          onRefreshPreview={async () => {
            onRefreshPreview()
            setPreview(unlockedPreview)
          }}
        />
      )
    }

    render(<Harness />)

    expect(screen.getByRole('button', { name: 'Start Prep' })).toBeDisabled()
    expect(screen.getByText('Pending records blocking preparation (1)')).toBeInTheDocument()
    expect(screen.getByText('Control mention')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'More actions for Control mention' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const removeDialog = screen.getByRole('dialog', { name: 'Remove record' })
    fireEvent.change(within(removeDialog).getByLabelText(/Reason for removing/i), {
      target: { value: 'Not part of this experiment' },
    })
    fireEvent.click(within(removeDialog).getByRole('button', { name: 'Remove record' }))

    await waitFor(() => expect(onRefreshPreview).toHaveBeenCalledOnce())
    expect(retireRecord).toHaveBeenCalledWith(
      'env-pre-prep',
      'target-3',
      0,
      'Not part of this experiment',
      expect.any(String),
    )

    expect(screen.getByRole('button', { name: 'Start Prep' })).toBeEnabled()
    expect(screen.getByText('Retired records (1)')).toBeInTheDocument()
    fireEvent.click(screen.getByText('Retired records (1)'))
    expect(screen.getByText('Not part of this experiment')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Curator decision' })).toBeInTheDocument()
  })

  it('auto-closes RemoveRecordDialog if its target disappears after refresh or parent closes', async () => {
    vi.mocked(retireRecord).mockRejectedValueOnce(new Error('Record version changed'))

    const pendingRecord = {
      envelope_id: 'env-pre-prep',
      object_id: 'obj-3',
      target_id: 'target-3',
      version: 0,
      review: 'pending',
      label: 'Control mention',
      reason: 'Pending review',
      adapter_key: 'gene',
    }

    const blockedPreview: CurationPrepPreview = {
      ready: false,
      summary_text: '1 extracted record is still pending review.',
      candidate_count: 2,
      unscoped_candidate_count: 0,
      preparable_candidate_count: 0,
      extraction_result_count: 1,
      conversation_message_count: 2,
      adapter_keys: [],
      discussed_adapter_keys: ['gene'],
      blocking_reasons: ['1 extracted record is still pending review.'],
      pending_records: [pendingRecord],
      retired_records: [],
    }

    const refreshedWithoutTarget: CurationPrepPreview = {
      ...blockedPreview,
      ready: true,
      blocking_reasons: [],
      pending_records: [],
    }

    function Harness() {
      const [preview, setPreview] = useState<CurationPrepPreview>(blockedPreview)
      return (
        <PrepScopeConfirmationDialog
          open={true}
          preview={preview}
          loading={false}
          submitting={false}
          error={null}
          onClose={vi.fn()}
          onConfirm={vi.fn()}
          onRefreshPreview={async () => {
            setPreview(refreshedWithoutTarget)
          }}
        />
      )
    }

    render(<Harness />)

    fireEvent.click(screen.getByRole('button', { name: 'More actions for Control mention' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const removeDialog = screen.getByRole('dialog', { name: 'Remove record' })
    fireEvent.change(within(removeDialog).getByLabelText(/Reason for removing/i), {
      target: { value: 'Already removed elsewhere' },
    })
    fireEvent.click(within(removeDialog).getByRole('button', { name: 'Remove record' }))

    expect(await screen.findByText('Record version changed')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Remove record' })).not.toBeInTheDocument()
    })
  })

  it('flags pending and extraction-time unread supplements in the confirmation dialog', () => {
    const preview: CurationPrepPreview = {
      ready: true,
      summary_text: 'Ready to prepare 3 candidates.',
      candidate_count: 3,
      unscoped_candidate_count: 0,
      preparable_candidate_count: 3,
      extraction_result_count: 1,
      conversation_message_count: 4,
      adapter_keys: ['gene'],
      discussed_adapter_keys: ['gene'],
      blocking_reasons: [],
      pending_supplements: [
        { pending_key: 'k-s1', display_name: 'Table_S1.pdf', state: 'waiting', pause_reason: null },
      ],
      extraction_pending_supplements: [
        { pending_key: 'k-s1', display_name: 'Table_S1.pdf', state: 'waiting', pause_reason: null },
        { pending_key: 'k-s2', display_name: 'Table_S2.xlsx', state: 'waiting', pause_reason: null },
      ],
    }

    render(
      <PrepScopeConfirmationDialog
        open={true}
        preview={preview}
        loading={false}
        submitting={false}
        error={null}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    )

    const warning = screen.getByTestId('prep-pending-supplements-warning')
    expect(warning).toHaveTextContent('Table_S1.pdf')
    expect(warning).toHaveTextContent('Table_S2.xlsx')
    expect(screen.getByRole('button', { name: 'Start Prep' })).toBeEnabled()
  })
})
