import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useWorkspaceReviewCompletion } from './useWorkspaceReviewCompletion'
import { fetchActiveReviewOperations, observeReviewOperation } from '../services/validationHistoryService'
vi.mock('../services/validationHistoryService', async (importOriginal) => ({
  ...await importOriginal<typeof import('../services/validationHistoryService')>(),
  fetchActiveReviewOperations: vi.fn(),
}))
afterEach(() => { vi.useRealTimers(); vi.resetAllMocks() })
it('refreshes the workspace after a background round finishes without any open control', async () => {
  const operation = { operation_id: 'round', session_id: 'workspace', state: 'running', artifact_count: 1, outcome: null }
  vi.mocked(fetchActiveReviewOperations).mockResolvedValueOnce([operation]).mockResolvedValue([])
  const refresh = vi.fn().mockResolvedValue(undefined)
  const hook = renderHook(() => useWorkspaceReviewCompletion('workspace', refresh))
  await waitFor(() => expect(fetchActiveReviewOperations).toHaveBeenCalledTimes(1))
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1), { timeout: 2500 })
  hook.unmount()
})
it('observes a submitted round that finishes between polls', async () => {
  vi.mocked(fetchActiveReviewOperations).mockResolvedValue([])
  const refresh = vi.fn().mockResolvedValue(undefined)
  const hook = renderHook(() => useWorkspaceReviewCompletion('workspace', refresh))
  await waitFor(() => expect(fetchActiveReviewOperations).toHaveBeenCalledTimes(1))
  act(() => observeReviewOperation({
    operation_id: 'fast', session_id: 'workspace', state: 'queued', artifact_count: 1, outcome: null,
  }))
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1), { timeout: 2500 })
  hook.unmount()
})

it('ignores an older active list after completion and aborts a refresh on teardown', async () => {
  vi.useFakeTimers()
  const operation = { operation_id: 'round', session_id: 'workspace', state: 'running', artifact_count: 1, outcome: null }
  let resolveList!: (operations: typeof operation[]) => void
  vi.mocked(fetchActiveReviewOperations)
    .mockImplementationOnce(() => new Promise(resolve => { resolveList = resolve }))
    .mockResolvedValue([])
  let finishRefresh!: () => void
  const refresh = vi.fn((_signal: AbortSignal) => new Promise<void>(resolve => { finishRefresh = resolve }))
  const hook = renderHook(() => useWorkspaceReviewCompletion('workspace', refresh))
  await act(async () => {
    observeReviewOperation({ ...operation, state: 'complete' })
    resolveList([operation])
  })
  const signal = refresh.mock.calls[0][0]
  expect(signal.aborted).toBe(false)
  hook.unmount()
  expect(signal.aborted).toBe(true)
  finishRefresh()
  await vi.advanceTimersByTimeAsync(3000)
  expect(fetchActiveReviewOperations).toHaveBeenCalledTimes(1)
  expect(refresh).toHaveBeenCalledTimes(1)
})
