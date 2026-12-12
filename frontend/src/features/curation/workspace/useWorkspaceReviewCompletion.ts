import { useEffect, useRef, useState } from 'react'
import {
  checkReviewScope, fetchActiveReviewOperations, isReviewActive, subscribeToReviewOperations,
} from '../services/validationHistoryService'

/** The page owns workspace refreshes even after Details closes. */
export function useWorkspaceReviewCompletion(sessionId: string, onCompleted: (signal: AbortSignal) => Promise<void>) {
  const refresh = useRef(onCompleted)
  refresh.current = onCompleted
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const active = new Set<string>()
    const finished = new Set<string>()
    const changedDuringPoll = new Set<string>()
    let pendingRefreshes = 0
    let timer: ReturnType<typeof setTimeout>
    setError(null)

    function finish(id: string) {
      active.delete(id)
      if (finished.has(id)) return
      finished.add(id)
      pendingRefreshes++
    }

    const unsubscribe = subscribeToReviewOperations(({ operation, source }) => {
      if (operation.session_id !== sessionId) return
      const id = operation.operation_id
      changedDuringPoll.add(id)
      // Clear the previous run before POST. The page can see the next run finish
      // before its reply arrives. Only a server observation can mark it active.
      if (source === 'resuming') {
        finished.delete(id)
        return
      }
      if (finished.has(id)) return
      if (isReviewActive(operation)) active.add(id)
      // Opening saved history by itself isn't a new completion.
      else if (source !== 'lookup' || active.has(id)) finish(id)
    })

    const poll = async () => {
      changedDuringPoll.clear()
      try {
        const operations = await fetchActiveReviewOperations(sessionId, signal)
        if (signal.aborted) return
        const current = new Set(operations.map(operation => {
          checkReviewScope(operation, sessionId)
          return operation.operation_id
        }))
        for (const id of active) {
          if (!changedDuringPoll.has(id) && !current.has(id)) finish(id)
        }
        for (const id of current) {
          if (changedDuringPoll.has(id)) continue
          finished.delete(id)
          active.add(id)
        }
        // A rejected save guard or refresh leaves this completion pending.
        if (pendingRefreshes > 0) {
          await refresh.current(signal)
          if (signal.aborted) return
          pendingRefreshes--
        }
        setError(null)
      } catch (failure) {
        if (!signal.aborted) setError(failure instanceof Error ? failure.message : 'Unable to observe background validation')
      } finally {
        if (!signal.aborted) timer = setTimeout(() => void poll(), 1000)
      }
    }
    void poll()
    return () => {
      controller.abort()
      clearTimeout(timer)
      unsubscribe()
    }
  }, [sessionId])
  return error
}
