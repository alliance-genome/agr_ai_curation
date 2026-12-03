import { afterEach, describe, expect, it, vi } from 'vitest'

import { restoreRecord, retireRecord } from './validationHistoryService'

describe('validationHistoryService record retirement commands', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('posts curator retirement to the envelope retire-record endpoint', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ decision: 'retire', retired: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    const result = await retireRecord('env/1', 'target-1', 2, 'Not from this study', 'req-1')
    expect(result).toEqual({ decision: 'retire', retired: true })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/envelopes/env%2F1/retire-record',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target_id: 'target-1',
          expected_version: 2,
          reason: 'Not from this study',
          request_id: 'req-1',
        }),
      }),
    )
  })

  it('surfaces backend conflict details when retireRecord fails', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'Record version changed; refresh before removing this record' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    await expect(
      retireRecord('env-1', 'target-1', 0, 'Duplicate', 'req-2'),
    ).rejects.toThrow('Record version changed; refresh before removing this record')
  })

  it('posts restoration to the envelope restore-record endpoint', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ target_id: 'target-1' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    await restoreRecord('env-1', 'target-1', 3, 'Bring back for review', 'req-3')
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/envelopes/env-1/restore-record',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          target_id: 'target-1',
          expected_version: 3,
          reason: 'Bring back for review',
          request_id: 'req-3',
        }),
      }),
    )
  })
})
