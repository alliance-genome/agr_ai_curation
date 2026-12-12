import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert, Button, Stack, TextField, Typography } from '@mui/material'
import { CurationWorkspaceRequestError } from '../services/curationWorkspaceService'
import {
  checkReviewScope, controlReview, fetchCandidateReviewOperation, fetchSessionReviewOperation,
  fetchReviewOperation, isReviewActive, observeReviewOperation, requestReview, subscribeToReviewOperations,
  type ReviewOperation,
} from '../services/validationHistoryService'

// Plain words for stop reasons whose code name would read as internals. Every other
// reason reads as its own words.
const STOP_WORDING: Record<string, string> = {
  source_projection_invalid: 'a system error stopped a save before it changed anything, and it was reported',
  curator_revalidation_required: 'a different validator answer would replace your edit on a validated reference; use Revalidate on that record if the new answer should replace your edit',
}
const reasonText = (reason: string) => STOP_WORDING[reason] ?? reason.replaceAll('_', ' ')

type PendingRequest = { id: string; guidance: string | null }

interface RevalidationProps {
  sessionId: string
  candidateId?: string
  beforeChange?: () => Promise<void>
  onHistoryChanged?: () => void
}

export default function RevalidationControls(props: RevalidationProps) {
  const storageKey = `workspace-review-request:${props.sessionId}:${props.candidateId ?? 'all'}`
  return <ReviewRound key={storageKey} storageKey={storageKey} {...props} />
}

function ReviewRound({ sessionId, candidateId, storageKey, onHistoryChanged, beforeChange }: RevalidationProps & { storageKey: string }) {
  const [guidance, setGuidance] = useState('')
  const [operation, setOperation] = useState<ReviewOperation | null>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const request = useRef<PendingRequest | null>(null)
  const loaded = operation !== undefined
  const operationId = operation?.operation_id
  const active = operation && isReviewActive(operation)
  const activeId = active ? operation.operation_id : null
  const results = operation?.outcome?.results
  const singleRecordRequiresRevalidation = results?.length === 1 && results[0].reason === 'curator_revalidation_required'
  const canContinue = operation?.state === 'needs_review'
    && !['record_or_access_changed', 'no_eligible_records', 'preparation_abandoned', 'source_projection_invalid', 'curator_revalidation_required'].includes(operation.outcome?.reason ?? '')
    && !singleRecordRequiresRevalidation
  const applyCommand = useCallback((saved: ReviewOperation) => {
    setError(null)
    setOperation(saved)
    if (!isReviewActive(saved)) onHistoryChanged?.()
  }, [onHistoryChanged])

  useEffect(() => {
    if (!loaded) {
      try {
        const stored = sessionStorage.getItem(storageKey)
        const pending = stored === null ? null : JSON.parse(stored)
        if (pending !== null && (typeof pending.id !== 'string' || (pending.guidance !== null && typeof pending.guidance !== 'string'))) throw new Error('Saved request identity is invalid')
        request.current = pending
        if (pending !== null) setGuidance(pending.guidance ?? '')
      } catch (failure) {
        setError(failure instanceof Error ? failure.message : 'Unable to restore saved request')
        return
      }
    }
    let controller: AbortController | undefined
    let timer: ReturnType<typeof setTimeout>
    const stop = () => { controller?.abort(); clearTimeout(timer) }
    const schedule = () => { timer = setTimeout(() => void poll(true), 1000) }
    const poll = async (recheck: boolean) => {
      controller = new AbortController()
      const { signal } = controller
      try {
        const next = activeId
          ? await fetchReviewOperation(activeId, signal)
          : candidateId
            ? await fetchCandidateReviewOperation(candidateId, signal)
            : await fetchSessionReviewOperation(sessionId, signal)
        if (signal.aborted) return
        if (activeId && !next) throw new Error('Missing status for the requested revalidation round.')
        if (next) checkReviewScope(next, sessionId, activeId ?? undefined)
        setError(null)
        setOperation(next)
        if (!next) return
        if (!activeId) observeReviewOperation(next, 'lookup')
        else if (isReviewActive(next)) schedule()
        else observeReviewOperation(next)
        // History loads independently and may predate a retried saved lookup.
        if (recheck && !isReviewActive(next)) onHistoryChanged?.()
      } catch (failure) {
        if (signal.aborted) return
        setError(failure instanceof Error ? failure.message : 'Unable to read revalidation status')
        if (!(failure instanceof CurationWorkspaceRequestError) || failure.status >= 500
          || failure.status === 408 || failure.status === 429) schedule()
      }
    }
    // A resume or stop can return after the initiating panel has closed.
    const unsubscribe = subscribeToReviewOperations(({ operation: next, source }) => {
      if (source !== 'control' || next.session_id !== sessionId) return
      if (!loaded) {
        // Until the scoped lookup resolves we don't know which round belongs here.
        stop()
        void poll(true)
      } else if (next.operation_id === operationId) {
        stop()
        applyCommand(next)
        if (activeId && !busy && isReviewActive(next)) schedule()
      }
    })
    if (!loaded) void poll(false)
    else if (activeId && !busy) schedule()
    return () => { unsubscribe(); stop() }
  }, [activeId, applyCommand, busy, candidateId, loaded, onHistoryChanged, operationId, sessionId, storageKey])

  function clearPendingRequest(submitted: PendingRequest) {
    if (sessionStorage.getItem(storageKey) === JSON.stringify(submitted)) {
      sessionStorage.removeItem(storageKey)
    }
    if (request.current?.id === submitted.id) request.current = null
  }
  async function start() {
    setBusy(true); setError(null)
    let submitted = request.current
    try {
      if (!submitted) {
        await beforeChange?.()
        submitted = { id: crypto.randomUUID(), guidance: guidance.trim() || null }
        request.current = submitted
      }
      sessionStorage.setItem(storageKey, JSON.stringify(submitted))
      const saved = await requestReview(sessionId, candidateId ? [candidateId] : [], submitted.guidance, submitted.id)
      clearPendingRequest(submitted)
      applyCommand(saved)
    } catch (failure) {
      if (submitted && failure instanceof CurationWorkspaceRequestError && failure.status === 422) {
        clearPendingRequest(submitted)
      }
      setError(failure instanceof Error ? failure.message : 'Unable to start revalidation')
    }
    finally { setBusy(false) }
  }
  async function control(action: 'cancel' | 'resume') {
    if (!operation) return
    setBusy(true); setError(null)
    try { await controlReview(operation, action) }
    catch (failure) { setError(failure instanceof Error ? failure.message : 'Unable to update revalidation') }
    finally { setBusy(false) }
  }
  return <Stack spacing={1}>
    <Typography variant="subtitle2">Request another validation round</Typography>
    <Typography variant="body2">An accepted answer may replace the current value. Edits you make after this request remain protected.</Typography>
    <TextField multiline label="Instructions (optional)" value={guidance} disabled={busy || Boolean(active) || request.current !== null} onChange={event => setGuidance(event.target.value)} />
    {error && <Alert severity="error">{error}</Alert>}
    {operation && <Stack spacing={0.5}>
      <Typography role="status">Revalidation: {operation.state.replaceAll('_', ' ')}</Typography>
      {operation.outcome?.excluded_records?.map(record => <Alert severity="warning" key={record.candidate_id}>Record {record.candidate_id}: {record.reason}</Alert>)}
      {operation.outcome?.message && <Typography variant="body2">{operation.outcome.message}</Typography>}
      {operation.outcome?.reason && <Typography variant="body2">Stopped: {reasonText(operation.outcome.reason)}</Typography>}
      {operation.outcome?.results?.map((result, index) => <Typography key={index} variant="body2">Review: {reasonText(result.reason ?? result.review.state)}</Typography>)}
      {operation.state === 'needs_review' && <Typography variant="body2">{canContinue && 'Continuing keeps the same allowance. '}To authorize a fresh bounded round, choose Revalidate.</Typography>}
    </Stack>}
    <Stack direction="row" spacing={1}>
      <Button disabled={!loaded || busy || Boolean(active)} onClick={() => void start()}>{request.current ? 'Retry this request' : candidateId ? 'Revalidate record' : 'Revalidate all records'}</Button>
      {active && <Button disabled={busy} onClick={() => void control('cancel')}>Stop revalidation</Button>}
      {canContinue && <Button disabled={busy} onClick={() => void control('resume')}>Continue existing round</Button>}
    </Stack>
  </Stack>
}
