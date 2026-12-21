import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  clearChatRoutePreference,
  fetchChatRoutePreference,
  fetchChatRouteTargets,
  getChatRoutePreferenceVersion,
  saveChatRoutePreference,
  subscribeChatRoutePreference,
} from './chatRoutePreferenceService'

const mockFetch = vi.fn()
global.fetch = mockFetch

const automatic = {
  mode: 'automatic', agent_id: null, flow_id: null, status: 'available', target: null,
}

describe('chatRoutePreferenceService', () => {
  beforeEach(() => vi.clearAllMocks())

  it('reads the confirmed preference with authenticated cookies', async () => {
    mockFetch.mockResolvedValue(new Response(JSON.stringify(automatic), { status: 200 }))
    await expect(fetchChatRoutePreference()).resolves.toEqual(automatic)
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
    await saveChatRoutePreference(update)
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-preference', {
      method: 'PUT',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(update),
    })
  })

  it('clears the persisted target through the canonical delete endpoint', async () => {
    mockFetch.mockResolvedValue(new Response(JSON.stringify(automatic), { status: 200 }))
    await clearChatRoutePreference()
    expect(mockFetch).toHaveBeenCalledWith('/api/users/me/chat-route-preference', {
      method: 'DELETE',
      credentials: 'include',
    })
  })

  it('rejects failed responses', async () => {
    mockFetch.mockResolvedValue(new Response('', { status: 500 }))
    await expect(fetchChatRoutePreference()).rejects.toThrow('Could not load your chat default.')
  })

  it('notifies subscribers and advances version when preferences are saved or cleared', async () => {
    const listener = vi.fn()
    const unsubscribe = subscribeChatRoutePreference(listener)
    const startVersion = getChatRoutePreferenceVersion()
    const agentPreference = {
      mode: 'agent' as const,
      agent_id: 'agent-1',
      flow_id: null,
      status: 'available' as const,
      target: {
        id: 'agent-1',
        kind: 'agent' as const,
        display_name: 'Agent One',
        description: null,
        category: null,
        available: true,
      },
    }

    try {
      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await saveChatRoutePreference({ mode: 'agent', agent_id: 'agent-1', flow_id: null })
      expect(listener).toHaveBeenCalledWith(agentPreference, 'mutation')
      expect(getChatRoutePreferenceVersion()).toBe(startVersion + 1)

      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
      await clearChatRoutePreference()
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')
      expect(getChatRoutePreferenceVersion()).toBe(startVersion + 2)
    } finally {
      unsubscribe()
    }

    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
    await clearChatRoutePreference()
    expect(listener).toHaveBeenCalledTimes(2)
  })

  it('shares confirmed reads with subscribers without letting stale GETs overwrite newer mutations', async () => {
    const listener = vi.fn()
    const unsubscribe = subscribeChatRoutePreference(listener)
    const agentPreference = {
      mode: 'agent' as const,
      agent_id: 'agent-1',
      flow_id: null,
      status: 'available' as const,
      target: {
        id: 'agent-1',
        kind: 'agent' as const,
        display_name: 'Agent One',
        description: null,
        category: null,
        available: true,
      },
    }

    try {
      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await fetchChatRoutePreference()
      expect(listener).toHaveBeenCalledWith(agentPreference, 'read')

      let resolveStaleGet!: (value: Response) => void
      mockFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { resolveStaleGet = resolve }))
      const staleReadPromise = fetchChatRoutePreference()

      mockFetch.mockResolvedValueOnce(new Response(JSON.stringify(automatic), { status: 200 }))
      await clearChatRoutePreference()
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')

      resolveStaleGet(new Response(JSON.stringify(agentPreference), { status: 200 }))
      await staleReadPromise
      expect(listener).toHaveBeenCalledTimes(2)
      expect(listener).toHaveBeenLastCalledWith(automatic, 'mutation')
    } finally {
      unsubscribe()
    }
  })

  it('deduplicates concurrent preference GET requests into one shared request', async () => {
    let resolveSharedGet!: (value: Response) => void
    mockFetch.mockReturnValueOnce(new Promise<Response>((resolve) => { resolveSharedGet = resolve }))

    const first = fetchChatRoutePreference()
    const second = fetchChatRoutePreference()
    expect(mockFetch).toHaveBeenCalledTimes(1)

    resolveSharedGet(new Response(JSON.stringify(automatic), { status: 200 }))
    await expect(Promise.all([first, second])).resolves.toEqual([automatic, automatic])
  })
})
