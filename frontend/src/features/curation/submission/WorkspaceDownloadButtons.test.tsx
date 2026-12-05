import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { CurationCandidate } from '@/features/curation/types'
import { useWorkspaceDownload } from './WorkspaceDownloadButtons'

const serviceMocks = vi.hoisted(() => ({
  fetchSubmissionPreview: vi.fn(),
}))

const downloadMocks = vi.hoisted(() => ({
  downloadFile: vi.fn(),
}))

vi.mock('@/features/curation/services/curationWorkspaceService', () => ({
  fetchSubmissionPreview: serviceMocks.fetchSubmissionPreview,
}))

vi.mock('./downloadFile', () => ({
  downloadFile: downloadMocks.downloadFile,
}))

function createDeferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function buildAcceptedCandidate(): CurationCandidate {
  return {
    candidate_id: 'cand-accepted-1',
    session_id: 'session-1',
    source: 'extracted',
    status: 'accepted',
    order: 0,
    adapter_key: 'gene',
    display_label: 'Accepted candidate',
    draft: {
      draft_id: 'draft-1',
      candidate_id: 'cand-accepted-1',
      adapter_key: 'gene',
      version: 1,
      fields: [],
      created_at: '2026-03-20T12:00:00Z',
      updated_at: '2026-03-20T12:00:00Z',
      metadata: {},
    },
    evidence_anchors: [],
    created_at: '2026-03-20T12:00:00Z',
    updated_at: '2026-03-20T12:00:00Z',
    metadata: {},
  }
}

describe('useWorkspaceDownload', () => {
  afterEach(() => {
    vi.clearAllMocks()
  })

  it('ignores a resolved download response after unmount', async () => {
    const deferred = createDeferred<unknown>()
    serviceMocks.fetchSubmissionPreview.mockReturnValue(deferred.promise)
    const onErrorChange = vi.fn()
    const candidates = [buildAcceptedCandidate()]

    const { result, unmount } = renderHook(() =>
      useWorkspaceDownload({
        sessionId: 'session-1',
        candidates,
        onErrorChange,
      }),
    )

    let pendingPromise: Promise<void>
    act(() => {
      pendingPromise = result.current.download('bundle')
    })

    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(1)
    expect(onErrorChange).toHaveBeenCalledTimes(1)
    expect(onErrorChange).toHaveBeenCalledWith(null)

    unmount()

    await act(async () => {
      deferred.resolve({
        submission: {
          readiness: [{ ready: true, blocking_reasons: [] }],
          payload: {
            payload_text: '{"records":[]}',
            content_type: 'application/json',
            filename: 'session-1.json',
          },
        },
      })
      await pendingPromise!
    })

    expect(downloadMocks.downloadFile).not.toHaveBeenCalled()
    expect(onErrorChange).toHaveBeenCalledTimes(1)
  })

  it('ignores a rejected download request after unmount', async () => {
    const deferred = createDeferred<unknown>()
    serviceMocks.fetchSubmissionPreview.mockReturnValue(deferred.promise)
    const onErrorChange = vi.fn()
    const candidates = [buildAcceptedCandidate()]

    const { result, unmount } = renderHook(() =>
      useWorkspaceDownload({
        sessionId: 'session-1',
        candidates,
        onErrorChange,
      }),
    )

    let pendingPromise: Promise<void>
    act(() => {
      pendingPromise = result.current.download('bundle')
    })

    unmount()

    await act(async () => {
      deferred.reject(new Error('Network failure'))
      await pendingPromise!
    })

    expect(downloadMocks.downloadFile).not.toHaveBeenCalled()
    expect(onErrorChange).toHaveBeenCalledTimes(1)
  })
})
