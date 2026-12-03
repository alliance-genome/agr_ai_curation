import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import RemoveRecordDialog from './RemoveRecordDialog'
import { retireRecord } from '../services/validationHistoryService'

vi.mock('../services/validationHistoryService', () => ({
  retireRecord: vi.fn(),
}))

const sampleRecord = {
  envelope_id: 'env-1',
  object_id: 'obj-1',
  target_id: 'target-1',
  version: 2,
  review: 'pending',
}

describe('RemoveRecordDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('requires a non-empty reason, flushes edits, calls retireRecord, and refreshes', async () => {
    vi.mocked(retireRecord).mockResolvedValue({ retired: true, publication: { ready: true } })
    const beforeChange = vi.fn().mockResolvedValue(undefined)
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const onClose = vi.fn()

    render(
      <RemoveRecordDialog
        beforeChange={beforeChange}
        onChanged={onChanged}
        onClose={onClose}
        open
        record={sampleRecord}
        recordLabel="crb[11A22] (background allele)"
      />,
    )

    expect(screen.getByText(/excludes it from active results/i)).toBeInTheDocument()
    expect(screen.getByText(/restore it anytime from Retired records/i)).toBeInTheDocument()

    const submit = screen.getByRole('button', { name: 'Remove record' })
    const input = screen.getByLabelText(/Reason for removing/i)

    expect(submit).toBeDisabled()

    fireEvent.change(input, { target: { value: '   ' } })
    expect(submit).toBeDisabled()

    fireEvent.change(input, {
      target: { value: 'Background allele mentioned in discussion, not from this study' },
    })
    expect(submit).toBeEnabled()

    fireEvent.click(submit)

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(beforeChange).toHaveBeenCalledOnce()
    expect(retireRecord).toHaveBeenCalledWith(
      'env-1',
      'target-1',
      2,
      'Background allele mentioned in discussion, not from this study',
      expect.any(String),
    )
    expect(onChanged).toHaveBeenCalledOnce()
  })

  it('prevents double submit while in flight', async () => {
    let resolveRetire!: (value: unknown) => void
    vi.mocked(retireRecord).mockReturnValue(
      new Promise((resolve) => {
        resolveRetire = resolve
      }),
    )
    const beforeChange = vi.fn().mockResolvedValue(undefined)
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const onClose = vi.fn()

    render(
      <RemoveRecordDialog
        beforeChange={beforeChange}
        onChanged={onChanged}
        onClose={onClose}
        open
        record={sampleRecord}
        recordLabel="Construct A"
      />,
    )

    fireEvent.change(screen.getByLabelText(/Reason for removing/i), {
      target: { value: 'Out of scope' },
    })
    const submit = screen.getByRole('button', { name: 'Remove record' })
    fireEvent.click(submit)

    await waitFor(() => expect(screen.getByRole('button', { name: 'Removing...' })).toBeDisabled())
    fireEvent.click(screen.getByRole('button', { name: 'Removing...' }))
    expect(retireRecord).toHaveBeenCalledTimes(1)

    resolveRetire({ retired: true })
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
  })

  it('displays errors cleanly and reuses the request id when retrying the same reason', async () => {
    vi.mocked(retireRecord)
      .mockRejectedValueOnce(new Error('Record "Construct A" still refers to this record; remove that record first, or keep this record'))
      .mockResolvedValueOnce({ retired: true })
    const beforeChange = vi.fn().mockResolvedValue(undefined)
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const onClose = vi.fn()

    render(
      <RemoveRecordDialog
        beforeChange={beforeChange}
        onChanged={onChanged}
        onClose={onClose}
        open
        record={sampleRecord}
        recordLabel="Allele B"
      />,
    )

    fireEvent.change(screen.getByLabelText(/Reason for removing/i), {
      target: { value: 'Not part of this experiment' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

    expect(
      await screen.findByText(/Record "Construct A" still refers to this record/i),
    ).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()

    const firstRequestId = vi.mocked(retireRecord).mock.calls[0][4]
    fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(vi.mocked(retireRecord).mock.calls[1][4]).toBe(firstRequestId)
  })

  it('reuses the exact same request id when retireRecord succeeds but onChanged fails and the curator retries', async () => {
    vi.mocked(retireRecord).mockResolvedValue({ retired: true })
    const beforeChange = vi.fn().mockResolvedValue(undefined)
    const onChanged = vi.fn()
      .mockRejectedValueOnce(new Error('Temporary refresh failure'))
      .mockResolvedValueOnce(undefined)
    const onClose = vi.fn()

    render(
      <RemoveRecordDialog
        beforeChange={beforeChange}
        onChanged={onChanged}
        onClose={onClose}
        open
        record={sampleRecord}
        recordLabel="Record A"
      />,
    )

    fireEvent.change(screen.getByLabelText(/Reason for removing/i), {
      target: { value: 'Outside the scope of this study' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

    expect(await screen.findByText('Temporary refresh failure')).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()

    const firstRequestId = vi.mocked(retireRecord).mock.calls[0][4]
    fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(vi.mocked(retireRecord)).toHaveBeenCalledTimes(2)
    expect(vi.mocked(retireRecord).mock.calls[1][4]).toBe(firstRequestId)
    expect(beforeChange).toHaveBeenCalledTimes(1)
  })

  it('provides a Refresh action on error that reloads state and clears the error', async () => {
    const uuidSpy = vi.spyOn(crypto, 'randomUUID')
      .mockReturnValueOnce('00000000-0000-4000-8000-000000000001')
      .mockReturnValueOnce('00000000-0000-4000-8000-000000000002')
    vi.mocked(retireRecord)
      .mockRejectedValueOnce(new Error('Record version changed; refresh before removing this record'))
      .mockResolvedValueOnce({ retired: true })
    const beforeChange = vi.fn().mockResolvedValue(undefined)
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const onClose = vi.fn()

    try {
      const { rerender } = render(
        <RemoveRecordDialog
          beforeChange={beforeChange}
          onChanged={onChanged}
          onClose={onClose}
          open
          record={sampleRecord}
          recordLabel="Record A"
        />,
      )

      fireEvent.change(screen.getByLabelText(/Reason for removing/i), {
        target: { value: 'Duplicate mention' },
      })
      fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

      expect(
        await screen.findByText('Record version changed; refresh before removing this record'),
      ).toBeInTheDocument()

      const firstRequestId = vi.mocked(retireRecord).mock.calls[0][4]
      fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))

      await waitFor(() => {
        expect(screen.queryByText('Record version changed; refresh before removing this record')).not.toBeInTheDocument()
      })
      expect(onChanged).toHaveBeenCalledTimes(1)

      // Rerender with updated version from refreshed workspace: typed reason stays, new request_id is minted.
      rerender(
        <RemoveRecordDialog
          beforeChange={beforeChange}
          onChanged={onChanged}
          onClose={onClose}
          open
          record={{ ...sampleRecord, version: 3 }}
          recordLabel="Record A"
        />,
      )
      expect(screen.getByLabelText(/Reason for removing/i)).toHaveValue('Duplicate mention')
      fireEvent.click(screen.getByRole('button', { name: 'Remove record' }))

      await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
      expect(vi.mocked(retireRecord).mock.calls[1][2]).toBe(3)
      expect(vi.mocked(retireRecord).mock.calls[1][4]).not.toBe(firstRequestId)
    } finally {
      uuidSpy.mockRestore()
    }
  })

  it('guards against synchronous rapid double clicks before React re-renders', async () => {
    let resolveBeforeChange!: () => void
    const beforeChange = vi.fn(
      () => new Promise<void>((resolve) => {
        resolveBeforeChange = resolve
      }),
    )
    vi.mocked(retireRecord).mockResolvedValue({ retired: true })
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const onClose = vi.fn()

    render(
      <RemoveRecordDialog
        beforeChange={beforeChange}
        onChanged={onChanged}
        onClose={onClose}
        open
        record={sampleRecord}
        recordLabel="Record A"
      />,
    )

    fireEvent.change(screen.getByLabelText(/Reason for removing/i), {
      target: { value: 'Out of scope' },
    })
    const submit = screen.getByRole('button', { name: 'Remove record' })
    fireEvent.click(submit)
    fireEvent.click(submit)

    expect(beforeChange).toHaveBeenCalledTimes(1)
    resolveBeforeChange()
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(retireRecord).toHaveBeenCalledTimes(1)
  })
})
