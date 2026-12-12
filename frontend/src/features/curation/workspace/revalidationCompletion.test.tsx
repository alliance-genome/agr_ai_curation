import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import ValidationHistoryPanel from '../grid/ValidationHistoryPanel'
import type { ReviewOperation } from '../services/validationHistoryService'
import { useWorkspaceReviewCompletion } from './useWorkspaceReviewCompletion'

const running: ReviewOperation = {
  session_id: 'workspace', operation_id: 'round', state: 'running', outcome: null, artifact_count: 1,
}
const complete = { ...running, state: 'complete' }
const stopped = { ...running, state: 'needs_review' }
const cancelled = { ...running, state: 'cancelled' }
const tick = (ms = 1000) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
const click = (name: string) => act(async () => { fireEvent.click(screen.getByRole('button', { name })) })
const revalidate = () => screen.getByRole('button', { name: 'Revalidate record' })

function fixture(initial: ReviewOperation | null = null) {
  let saved = initial
  const refresh = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
  const commands: string[] = []
  const status = vi.fn(async (_signal: AbortSignal) => Response.json(saved))
  const latest = vi.fn(async (_signal: AbortSignal) => Response.json(saved))
  const history = vi.fn(async () => Response.json({
    baseline: { id: 'baseline', sha256: 'hash' }, entries: [], episode_id: null, next_after: null,
    record: {
      original: null, curator_overrides: [], selections: [],
      current: { fields: [{ field: 'value', value: 'History ' + saved?.state }], truncated: false },
    },
  }))
  const active = vi.fn(async () => Response.json(saved?.state === 'running' ? [saved] : []))
  const submit = vi.fn(async () => running)
  const resume = vi.fn(async () => running)
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = String(input).replace('/api/curation-workspace/', '')
    if (init?.method === 'POST') {
      commands.push(path)
      if (path === 'sessions/workspace/review-operations') saved = await submit()
      else if (path === 'review-operations/round/resume') saved = await resume()
      else if (path === 'review-operations/round/cancel') saved = cancelled
      else throw new Error(path)
      return Response.json(saved)
    }
    if (path === 'sessions/workspace/review-operations') return active()
    if (path === 'sessions/other/review-operations') return Response.json([])
    if (path === 'candidates/record/review-operation') return latest(init!.signal!)
    if (path === 'review-operations/round') return status(init!.signal!)
    if (path === 'candidates/record/validation-history?after=0') return history()
    throw new Error(path)
  })

  function Workspace({ open, session }: { open: boolean; session: string }) {
    const error = useWorkspaceReviewCompletion(session, refresh)
    return <>
      {error && <span>{error}</span>}
      {open && <ValidationHistoryPanel sessionId={session} candidateId="record" onChanged={refresh} />}
    </>
  }
  const view = render(<Workspace session="workspace" open />)
  const details = (open: boolean, session = 'workspace') =>
    view.rerender(<Workspace session={session} open={open} />)
  return {
    refresh, commands, status, latest, history, active, submit, resume, details,
    save: (next: ReviewOperation | null) => { saved = next },
  }
}

beforeEach(() => { vi.useFakeTimers(); sessionStorage.clear() })
afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers() })

it.each(['page', 'dialog'])('refreshes once when the %s sees completion first', async first => {
  const app = fixture()
  await tick(0)
  await click('Revalidate record')
  await tick()
  app.save(complete)
  if (first === 'dialog') app.active.mockResolvedValueOnce(Response.json([running]))
  else app.status.mockResolvedValueOnce(Response.json(running))
  await tick()
  await tick(4000)
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['sessions/workspace/review-operations'])
})

it('recovers a 503 after closing and reopening Details without a second command', async () => {
  const app = fixture()
  await tick(0)
  await click('Revalidate record')
  app.details(false)
  await tick()
  app.details(true)
  await tick(0)
  app.status.mockResolvedValueOnce(Response.json({ detail: 'Temporarily unavailable' }, { status: 503 }))
  await tick()
  expect(screen.getByText('Temporarily unavailable')).toBeVisible()
  expect(revalidate()).toBeDisabled()
  app.save(complete)
  await tick(4000)
  expect(app.status).toHaveBeenCalledTimes(2)
  expect(screen.queryByText('Temporarily unavailable')).toBeNull()
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(revalidate()).toBeEnabled()
  expect(app.commands).toEqual(['sessions/workspace/review-operations'])
  expect(app.refresh).toHaveBeenCalledTimes(1)
})

it.each([
  { initial: running, refreshes: 1 },
  { initial: complete, refreshes: 0 },
])('reconciles history when a failed saved lookup recovers after opening on $initial.state', async ({ initial, refreshes }) => {
  const app = fixture(initial)
  await tick(0)
  app.details(false)
  app.history.mockClear()
  app.latest.mockClear().mockResolvedValueOnce(Response.json({ detail: 'Lookup failed' }, { status: 503 }))
  app.details(true)
  await tick(0)
  expect(screen.getByText('Lookup failed')).toBeVisible()
  expect(screen.getByText('History ' + initial.state)).toBeVisible()
  app.save(complete)
  await tick(3000)
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(revalidate()).toBeEnabled()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(app.latest).toHaveBeenCalledTimes(2)
  expect(app.history).toHaveBeenCalledTimes(2)
  expect(app.refresh).toHaveBeenCalledTimes(refreshes)
  expect(app.commands).toEqual([])
})

it.each([true, false])('handles immediate completion with Details open = %s', async open => {
  const app = fixture()
  app.submit.mockResolvedValueOnce(complete)
  await tick(0)
  await click('Revalidate record')
  app.details(open)
  await tick(3000)
  app.details(true)
  await tick(0)
  expect(screen.getByText('History complete')).toBeVisible()
  expect(revalidate()).toBeEnabled()
  expect(app.status).not.toHaveBeenCalled()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['sessions/workspace/review-operations'])
})

it.each([
  { open: true, immediate: false },
  { open: false, immediate: false },
  { open: true, immediate: true },
  { open: false, immediate: true },
])('refreshes both completions for the same ID after resume (%o)', async ({ open, immediate }) => {
  const app = fixture(running)
  await tick(0)
  app.save(stopped)
  await tick()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  if (immediate) app.resume.mockResolvedValueOnce(complete)
  await click('Continue existing round')
  app.details(open)
  if (!immediate) {
    await tick()
    expect(app.refresh).toHaveBeenCalledTimes(1)
    app.save(complete)
  }
  await tick(4000)
  app.details(true)
  await tick(0)
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(app.refresh).toHaveBeenCalledTimes(2)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})

it('observes a fast resume after Details closes before the command returns', async () => {
  const app = fixture(stopped)
  let release!: (value: ReviewOperation) => void
  app.resume.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  await click('Continue existing round')
  app.details(false)
  await act(async () => release(running))
  app.save(complete)
  await tick(3000)
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})

it.each([true, false])('follows a delayed resume after reopening Details with lookup pending = %s', async pending => {
  const app = fixture(stopped)
  let release!: (value: ReviewOperation) => void
  app.resume.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  await click('Continue existing round')
  app.details(false)
  let finishLookup!: (value: Response) => void
  if (pending) app.latest.mockImplementationOnce(() => new Promise(resolve => { finishLookup = resolve }))
  app.details(true)
  await tick(0)
  expect(screen.getByText('History needs_review')).toBeVisible()
  if (!pending) expect(screen.getByText('Revalidation: needs review')).toBeVisible()
  await act(async () => release({ ...running, state: 'queued' }))
  if (pending) {
    expect(app.latest.mock.calls[1][0].aborted).toBe(true)
    await act(async () => finishLookup(Response.json(stopped)))
  }
  expect(screen.getByText('Revalidation: queued')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Continue existing round' })).toBeNull()
  app.save(complete)
  await tick(4000)
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(revalidate()).toBeEnabled()
  expect(app.status).toHaveBeenCalledTimes(1)
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})

it.each([
  { ...complete, operation_id: 'another' },
  { ...complete, session_id: 'other' },
])('ignores a delayed resume in Details for $session_id/$operation_id', async current => {
  const app = fixture(stopped)
  let release!: (value: ReviewOperation) => void
  app.resume.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  await click('Continue existing round')
  app.details(false)
  app.save(current)
  app.details(true, current.session_id)
  await tick(0)
  await act(async () => release(running))
  app.save(complete)
  await tick(3000)
  expect(screen.getByText('Revalidation: complete')).toBeVisible()
  expect(screen.getByText('History complete')).toBeVisible()
  expect(app.status).not.toHaveBeenCalled()
  expect(app.refresh).toHaveBeenCalledTimes(current.session_id === 'workspace' ? 1 : 0)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})

it('discards a late status response after Stop', async () => {
  const app = fixture(running)
  let release!: (value: Response) => void
  app.status.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  await tick()
  await click('Stop revalidation')
  expect(app.status.mock.calls[0][0].aborted).toBe(true)
  await act(async () => release(Response.json(running)))
  await tick(3000)
  expect(screen.getByText('Revalidation: cancelled')).toBeVisible()
  expect(screen.getByText('History cancelled')).toBeVisible()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['review-operations/round/cancel'])
  expect(app.status).toHaveBeenCalledTimes(1)
})

it('retains completion through a blocked save and failed refresh, then stops retrying', async () => {
  const app = fixture(running)
  const read = vi.fn().mockRejectedValueOnce(new Error('Read failed')).mockResolvedValue(undefined)
  let dirty = true
  app.refresh.mockImplementation(async () => {
    if (dirty) throw new Error('Unsaved edits')
    await read()
  })
  await tick(0)
  app.save(complete)
  await tick()
  expect(screen.getByText('Unsaved edits')).toBeVisible()
  expect(read).not.toHaveBeenCalled()
  expect(screen.getByText('History complete')).toBeVisible()
  dirty = false
  await tick()
  expect(screen.getByText('Read failed')).toBeVisible()
  await tick(5000)
  expect(screen.queryByText('Read failed')).toBeNull()
  expect(app.refresh).toHaveBeenCalledTimes(3)
  expect(read).toHaveBeenCalledTimes(2)
  expect(app.status).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual([])
})

it('abandons old status, errors and pending completions on session change', async () => {
  const app = fixture(running)
  let release!: (value: Response) => void
  app.status.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  app.refresh.mockRejectedValueOnce(new Error('Old refresh failed'))
  await tick(0)
  app.save(complete)
  await tick()
  expect(screen.getByText('Old refresh failed')).toBeVisible()
  app.save(null)
  app.details(true, 'other')
  expect(app.status.mock.calls[0][0].aborted).toBe(true)
  await act(async () => release(Response.json(complete)))
  await tick(4000)
  expect(screen.queryByText('Old refresh failed')).toBeNull()
  expect(screen.queryByRole('status')).toBeNull()
  expect(revalidate()).toBeEnabled()
  expect(app.status).toHaveBeenCalledTimes(1)
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual([])
})

it('retries the saved status lookup and rejects unrelated operations without enabling a new round', async () => {
  const app = fixture(running)
  await tick(0)
  app.details(false)
  app.latest.mockResolvedValueOnce(Response.json({ detail: 'Lookup failed' }, { status: 503 }))
  app.details(true)
  await tick(0)
  expect(screen.getByText('Lookup failed')).toBeVisible()
  expect(revalidate()).toBeDisabled()
  await tick()
  expect(screen.queryByText('Lookup failed')).toBeNull()
  app.status.mockResolvedValueOnce(Response.json({ ...complete, operation_id: 'another' }))
    .mockResolvedValueOnce(Response.json({ ...complete, session_id: 'other' }))
  await tick(2000)
  expect(screen.getByRole('alert')).toHaveTextContent('does not match')
  expect(revalidate()).toBeDisabled()
  expect(app.refresh).not.toHaveBeenCalled()
  app.save(complete)
  await tick(2000)
  expect(screen.queryByRole('alert')).toBeNull()
  expect(revalidate()).toBeEnabled()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual([])
})

it('keeps the next same-ID completion while the prior refresh is still pending', async () => {
  const app = fixture(running)
  let release!: () => void
  app.refresh.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  app.save(stopped)
  await tick()
  await click('Continue existing round')
  app.details(false)
  app.save(complete)
  await tick()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  await act(async () => release())
  await tick(4000)
  expect(app.refresh).toHaveBeenCalledTimes(2)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})

it('counts the stop and fast resume between page polls when Details reopens', async () => {
  const app = fixture()
  await tick(0)
  await click('Revalidate record')
  app.details(false)
  app.save(stopped)
  app.details(true)
  await tick(0)
  await click('Continue existing round')
  app.details(false)
  app.save(complete)
  await tick(4000)
  expect(app.refresh).toHaveBeenCalledTimes(2)
  expect(app.commands).toEqual(['sessions/workspace/review-operations', 'review-operations/round/resume'])
})

it('keeps watching a closed round when the active list fails', async () => {
  const app = fixture()
  await tick(0)
  await click('Revalidate record')
  app.details(false)
  app.active.mockResolvedValueOnce(Response.json({ detail: 'List failed' }, { status: 503 }))
  await tick()
  expect(screen.getByText('List failed')).toBeVisible()
  app.save(complete)
  await tick(3000)
  expect(screen.queryByText('List failed')).toBeNull()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.status).not.toHaveBeenCalled()
  expect(app.commands).toEqual(['sessions/workspace/review-operations'])
})

it('does not count a delayed resume reply again after the page saw that run finish', async () => {
  const app = fixture(stopped)
  let release!: (value: ReviewOperation) => void
  app.resume.mockImplementationOnce(() => new Promise(resolve => { release = resolve }))
  await tick(0)
  await click('Continue existing round')
  app.details(false)
  app.save(running)
  await tick()
  app.save(complete)
  await tick()
  expect(app.refresh).toHaveBeenCalledTimes(1)
  await act(async () => release(complete))
  await tick(3000)
  expect(app.refresh).toHaveBeenCalledTimes(1)
  expect(app.commands).toEqual(['review-operations/round/resume'])
})
