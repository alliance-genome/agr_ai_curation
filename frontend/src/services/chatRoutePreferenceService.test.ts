import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  clearChatRoutePreference,
  fetchChatRoutePreference,
  fetchChatRouteTargets,
  getChatRoutePreferenceAuthGeneration,
  getChatRoutePreferenceVersion,
  resetChatRoutePreferenceState,
  saveChatRoutePreference,
  subscribeChatRoutePreference,
  type ChatRoutePreference,
} from './chatRoutePreferenceService'

const mockFetch = vi.fn()
global.fetch = mockFetch

const automatic: ChatRoutePreference = {
  mode: 'automatic', agent_id: null, flow_id: null, status: 'available', target: null,
}

const agentPreference: ChatRoutePreference = {
  mode: 'agent',
  agent_id: 'agent-1',
  flow_id: null,
  status: 'available',
  target: {
    id: 'agent-1',
    kind: 'agent',
    display_name: 'Agent One',
    description: null,
    category: null,
    available: true,
  },
}

const flowPreference: ChatRoutePreference = {
  mode: 'flow',
  agent_id: null,
  flow_id: 'flow-2',
  status: 'available',
  target: {
    id: 'flow-2',
    kind: 'flow',
    display_name: 'Flow Two',
    description: null,
    category: null,
    available: true,
  },
}

describe('chatRoutePreferenceService', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    resetChatRoutePreferenceState()
  })

  it('reads the confirmed preference with authenticated cookies', async () => {
    mockFetch.mockResolvedValue(new Response(JSON.stringify(automatic), { status: 200 }))
    await expect(fetchChatRoutePreference('user-1')).resolves.toEqual(automatic)
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-preference', {
      credentials: 'include',
    })
  })

  it('reads only the server-authorized picker targets', async () => {
    const targets = [{ id: 'agent-1', kind: 'agent', display_name: 'Agent One', available: true }]
    mockFetch.mockResolvedValue(new Response(JSON.stringify({ targets }), { status: 200 }))
    await expect(fetchChatRouteTargets()).resolves.toEqual(targets)
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-targets', {
      credentials: 'include',
    })
  })

  it('atomically replaces an agent preference with a complete payload', async () => {
    mockFetch.mockResolvedValue(new Response(JSON.stringify(automatic), { status: 200 }))
    const update = { mode: 'agent' as const, agent_id: 'agent-1', flow_id: null }
    await saveChatRoutePreference('user-1', update)
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-preference', {
      method: 'PUT',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(update),
    })
  })

  it('clears the persisted target through the canonical delete endpoint', async () => {
    mockFetch.mockResolvedValue(new Response(JSON.stringify(automatic), { status: 200 }))
    await clearChatRoutePreference('user-1')
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-preference', {
      method: 'DELETE',
      credentials: 'include',
    })
  })

  it('rejects failed responses', async () => {
    mockFetch.mockResolvedValue(new Response('', { status: 500 }))
    await expect(fetchChatRoutePreference('user-1')).rejects.toThrow('Could not load your chat default.')
  })

  it('notifies subscribers and advances version when preferences are saved or cleared', async () => {
    const listener = vi.fn()
    const unsubscribe = subscribeChatRoutePreference('user-1', listener)
    const startVersion = getChatRoutePreferenceVersion('user-1')

    try {
      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await saveChatRoutePreference('user-1', { mode: 'agent', agent_id: 'agent-1', flow_id: null })
      expect(listener).toHaveBeenCalledWith(agentPreference, 'mutation')
      expect(getChatRoutePreferenceVersion('user-1')).toBe(startVersion + 1)

      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
      await clearChatRoutePreference('user-1')
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')
      expect(getChatRoutePreferenceVersion('user-1')).toBe(startVersion + 2)
    } finally {
      unsubscribe()
    }

    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
    await clearChatRoutePreference('user-1')
    expect(listener).toHaveBeenCalledTimes(2)
  })

  it('shares confirmed reads with subscribers without letting stale GETs overwrite newer mutations', async () => {
    const listener = vi.fn()
    const unsubscribe = subscribeChatRoutePreference('user-1', listener)

    try {
      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await fetchChatRoutePreference('user-1')
      expect(listener).toHaveBeenCalledWith(agentPreference, 'read')

      let resolveStaleGet!: (value: Response) => void
      mockFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { resolveStaleGet = resolve }))
      const staleReadPromise = fetchChatRoutePreference('user-1')

      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
      await clearChatRoutePreference('user-1')
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')

      resolveStaleGet(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await staleReadPromise
      expect(listener).toHaveBeenCalledTimes(2)
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')
    } finally {
      unsubscribe()
    }
  })

  it('deduplicates concurrent preference GET requests for the same user into one shared request', async () => {
    let resolveSharedGet!: (value: Response) => void
    mockFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { resolveSharedGet = resolve }))

    const first = fetchChatRoutePreference('user-1')
    const second = fetchChatRoutePreference('user-1')
    expect(mockFetch).toHaveBeenCalledTimes(1)

    resolveSharedGet(new Response(JSON.stringify(automatic), { status: 200 }))
    await expect(Promise.all([first, second])).resolves.toEqual([automatic, automatic])
  })

  it('isolates pending GET reads and subscriber notifications across different users', async () => {
    const listenerA = vi.fn()
    const listenerB = vi.fn()
    const unsubscribeA = subscribeChatRoutePreference('user-a', listenerA)
    const unsubscribeB = subscribeChatRoutePreference('user-b', listenerB)

    let resolveUserAGet!: (value: Response) => void
    let resolveUserBGet!: (value: Response) => void
    mockFetch
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolveUserAGet = resolve }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolveUserBGet = resolve }))

    try {
      const requestA = fetchChatRoutePreference('user-a')
      const requestB = fetchChatRoutePreference('user-b')
      expect(mockFetch).toHaveBeenCalledTimes(2)

      resolveUserAGet(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await expect(requestA).resolves.toEqual(agentPreference)
      expect(listenerA).toHaveBeenCalledTimes(1)
      expect(listenerA).toHaveBeenCalledWith(agentPreference, 'read')
      expect(listenerB).not.toHaveBeenCalled()

      resolveUserBGet(new Response(JSON.stringify(flowPreference), { status: 200 }))
      await expect(requestB).resolves.toEqual(flowPreference)
      expect(listenerB).toHaveBeenCalledTimes(1)
      expect(listenerB).toHaveBeenCalledWith(flowPreference, 'read')
      expect(listenerA).toHaveBeenCalledTimes(1)
    } finally {
      unsubscribeA()
      unsubscribeB()
    }
  })

  it('isolates pending save and clear mutations across users and invalidates them on auth reset', async () => {
    const preResetListenerA = vi.fn()
    const preResetListenerB = vi.fn()
    const postResetListenerA = vi.fn()
    const postResetListenerB = vi.fn()
    const unsubscribePreResetA = subscribeChatRoutePreference('user-a', preResetListenerA)
    const unsubscribePreResetB = subscribeChatRoutePreference('user-b', preResetListenerB)
    let unsubscribePostResetA: (() => void) | null = null
    let unsubscribePostResetB: (() => void) | null = null

    let resolveUserASave!: (value: Response) => void
    let resolveUserAClear!: (value: Response) => void
    let resolvePreResetGet!: (value: Response) => void
    let resolvePostResetGet!: (value: Response) => void
    mockFetch
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolveUserASave = resolve }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolveUserAClear = resolve }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolvePreResetGet = resolve }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolvePostResetGet = resolve }))
      .mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))

    try {
      const startVersionB = getChatRoutePreferenceVersion('user-b')
      const startGeneration = getChatRoutePreferenceAuthGeneration()

      const pendingSave = saveChatRoutePreference('user-a', {
        mode: 'agent',
        agent_id: 'agent-1',
        flow_id: null,
      })
      const pendingClear = clearChatRoutePreference('user-a')
      const preResetGet = fetchChatRoutePreference('user-a')

      resetChatRoutePreferenceState()
      expect(getChatRoutePreferenceAuthGeneration()).toBe(startGeneration + 1)
      expect(getChatRoutePreferenceVersion('user-b')).toBeGreaterThan(startVersionB)

      unsubscribePostResetA = subscribeChatRoutePreference('user-a', postResetListenerA)
      unsubscribePostResetB = subscribeChatRoutePreference('user-b', postResetListenerB)

      // Same-user fetch after an auth reset must not reuse the pre-reset pending promise.
      const postResetGet = fetchChatRoutePreference('user-a')
      expect(mockFetch).toHaveBeenCalledTimes(4)

      resolveUserASave(new Response(JSON.stringify(agentPreference), { status: 200 }))
      resolveUserAClear(new Response(JSON.stringify(automatic), { status: 200 }))
      resolvePreResetGet(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await Promise.all([pendingSave, pendingClear, preResetGet])

      expect(preResetListenerA).not.toHaveBeenCalled()
      expect(preResetListenerB).not.toHaveBeenCalled()
      expect(postResetListenerA).not.toHaveBeenCalled()
      expect(postResetListenerB).not.toHaveBeenCalled()

      resolvePostResetGet(new Response(JSON.stringify(flowPreference), { status: 200 }))
      await expect(postResetGet).resolves.toEqual(flowPreference)
      expect(postResetListenerA).toHaveBeenCalledTimes(1)
      expect(postResetListenerA).toHaveBeenCalledWith(flowPreference, 'read')
      expect(preResetListenerA).not.toHaveBeenCalled()
      expect(postResetListenerB).not.toHaveBeenCalled()

      await clearChatRoutePreference('user-a')
      expect(postResetListenerA).toHaveBeenCalledTimes(2)
      expect(postResetListenerA).toHaveBeenLastCalledWith(automatic, 'mutation')
      expect(preResetListenerA).not.toHaveBeenCalled()
      expect(postResetListenerB).not.toHaveBeenCalled()
    } finally {
      unsubscribePreResetA()
      unsubscribePreResetB()
      unsubscribePostResetA?.()
      unsubscribePostResetB?.()
    }
  })
})
