import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  buildCurationInventoryBackState,
  buildCurationNextSessionQueryParams,
  buildCurationQueueNavigationState,
  clearCurationInventoryReturnSnapshot,
  fetchCurationNextSession,
  isSafeCurationInventoryHref,
  readCurationInventoryBackState,
  readCurationInventoryReturnSnapshot,
  readCurationQueueNavigationState,
  saveCurationInventoryReturnSnapshot,
} from './curationQueueNavigationService'

describe('curationQueueNavigationService', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('serializes queue navigation filters and navigation params', () => {
    const params = buildCurationNextSessionQueryParams({
      current_session_id: 'session-2',
      direction: 'previous',
      filters: {
        statuses: ['in_progress'],
        adapter_keys: ['gene'],
        tags: ['priority'],
        flow_run_id: 'flow-1',
        document_id: 'doc-1',
        search: '  APOE  ',
        prepared_between: {
          from_at: '2026-03-01T00:00:00Z',
          to_at: '2026-03-10T00:00:00Z',
        },
        last_worked_between: {
          from_at: '2026-03-11T00:00:00Z',
          to_at: '2026-03-20T00:00:00Z',
        },
        saved_view_id: null,
      },
      sort_by: 'prepared_at',
      sort_direction: 'desc',
    })

    expect(params.get('current_session_id')).toBe('session-2')
    expect(params.get('direction')).toBe('previous')
    expect(params.has('inventory_scope')).toBe(false)
    expect(params.getAll('status')).toEqual(['in_progress'])
    expect(params.getAll('adapter_key')).toEqual(['gene'])
    expect(params.has('curator_id')).toBe(false)
    expect(params.getAll('tag')).toEqual(['priority'])
    expect(params.get('flow_run_id')).toBe('flow-1')
    expect(params.get('document_id')).toBe('doc-1')
    expect(params.get('search')).toBe('APOE')
    expect(params.get('prepared_from')).toBe('2026-03-01T00:00:00Z')
    expect(params.get('prepared_to')).toBe('2026-03-10T00:00:00Z')
    expect(params.get('last_worked_from')).toBe('2026-03-11T00:00:00Z')
    expect(params.get('last_worked_to')).toBe('2026-03-20T00:00:00Z')
    expect(params.get('sort_by')).toBe('prepared_at')
    expect(params.get('sort_direction')).toBe('desc')
  })

  it('surfaces API error details from failed queue navigation requests', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: 'Queue unavailable' }), {
          status: 503,
          headers: {
            'Content-Type': 'application/json',
          },
        }),
      ),
    )

    await expect(fetchCurationNextSession({ sort_by: 'prepared_at' })).rejects.toThrow(
      'Queue unavailable',
    )
  })

  it('validates internal curation inventory return hrefs and preserves return state across queue navigation', () => {
    expect(isSafeCurationInventoryHref('/curation')).toBe(true)
    expect(isSafeCurationInventoryHref('/curation?page=2&status=in_progress')).toBe(true)
    expect(isSafeCurationInventoryHref('/curation/session-1')).toBe(false)
    expect(isSafeCurationInventoryHref('//evil.example/curation')).toBe(false)
    expect(isSafeCurationInventoryHref('https://evil.example/curation')).toBe(false)

    const validReturn = {
      href: '/curation?view=flow_runs&status=in_progress',
      scrollTop: 340,
      sessionId: 'session-9',
      expandedFlowRunId: 'flow-7',
      flowRunPage: 2,
    }
    const queueState = buildCurationQueueNavigationState(
      { sort_by: 'prepared_at', sort_direction: 'desc' },
      null,
      validReturn,
    )
    expect(readCurationQueueNavigationState(queueState)?.inventoryReturn).toEqual(validReturn)

    const unsafeState = readCurationQueueNavigationState({
      queueRequest: { sort_by: 'prepared_at', sort_direction: 'desc' },
      inventoryReturn: { href: 'https://evil.example/phish', scrollTop: 100 },
    })
    expect(unsafeState?.inventoryReturn).toBeUndefined()

    const backState = buildCurationInventoryBackState(validReturn)
    expect(readCurationInventoryBackState(backState)).toEqual(validReturn)

    saveCurationInventoryReturnSnapshot(validReturn)
    expect(readCurationInventoryReturnSnapshot(validReturn.href)).toEqual(validReturn)
    expect(readCurationInventoryReturnSnapshot('/curation?page=3')).toBeNull()
    clearCurationInventoryReturnSnapshot()
    expect(readCurationInventoryReturnSnapshot(validReturn.href)).toBeNull()
  })
})
