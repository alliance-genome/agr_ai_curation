import { act, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getChatLocalStorageKeys } from '@/lib/chatCacheKeys'
import {
  fetchChatRoutePreference,
  getChatRoutePreferenceAuthGeneration,
  resetChatRoutePreferenceState,
  subscribeChatRoutePreference,
} from '@/services/chatRoutePreferenceService'
import { RUNTIME_CONFIG_GLOBAL } from '@/utils/env'
import { AuthProvider, useAuth } from './AuthContext'

const legacyChatStorageKeys = {
  messages: 'chat-messages',
  sessionId: 'chat-session-id',
  activeDocument: 'chat-active-document',
  userId: 'chat-user-id',
  pdfViewerSession: 'pdf-viewer-session',
} as const

vi.mock('@/services/logger', () => ({
  logger: {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}))

function AuthProbe() {
  const { isAuthenticated, isLoading, authUnavailable, user } = useAuth()

  return (
    <>
      <div data-testid="auth-status">{isAuthenticated ? 'authenticated' : 'anonymous'}</div>
      <div data-testid="auth-loading">{isLoading ? 'loading' : 'ready'}</div>
      <div data-testid="auth-unavailable">{authUnavailable ? 'unavailable' : 'available'}</div>
      <div data-testid="auth-user">{user?.uid ?? 'none'}</div>
    </>
  )
}

describe('AuthProvider dev-mode bootstrap', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    delete window[RUNTIME_CONFIG_GLOBAL]
    vi.mocked(global.fetch).mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllEnvs()
    delete window[RUNTIME_CONFIG_GLOBAL]
  })

  it('clears legacy chat storage during dev-mode bootstrap without touching namespaced state', async () => {
    vi.stubEnv('VITE_DEV_MODE', 'true')

    const scopedKeys = getChatLocalStorageKeys('dev-user-123')

    localStorage.setItem(scopedKeys.messages, '[{"role":"assistant","content":"hi"}]')
    localStorage.setItem(scopedKeys.sessionId, 'durable-session-42')
    localStorage.setItem(scopedKeys.activeDocument, '{"id":"doc-42"}')
    localStorage.setItem(scopedKeys.pdfViewerSession, '{"documentId":"doc-42"}')
    localStorage.setItem(legacyChatStorageKeys.messages, '[{"role":"user","content":"stale"}]')
    localStorage.setItem(legacyChatStorageKeys.sessionId, 'legacy-session')
    localStorage.setItem(legacyChatStorageKeys.activeDocument, '{"id":"legacy-doc"}')
    localStorage.setItem(legacyChatStorageKeys.userId, 'legacy-user')
    localStorage.setItem(legacyChatStorageKeys.pdfViewerSession, '{"documentId":"legacy-doc"}')

    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    )

    expect(screen.getByTestId('auth-status')).toHaveTextContent('authenticated')
    expect(screen.getByTestId('auth-loading')).toHaveTextContent('ready')
    expect(screen.getByTestId('auth-user')).toHaveTextContent('dev-user-123')

    await waitFor(() => {
      expect(localStorage.getItem(legacyChatStorageKeys.messages)).toBeNull()
    })

    expect(localStorage.getItem(legacyChatStorageKeys.sessionId)).toBeNull()
    expect(localStorage.getItem(legacyChatStorageKeys.activeDocument)).toBeNull()
    expect(localStorage.getItem(legacyChatStorageKeys.userId)).toBeNull()
    expect(localStorage.getItem(legacyChatStorageKeys.pdfViewerSession)).toBeNull()

    expect(localStorage.getItem(scopedKeys.messages)).toBe('[{"role":"assistant","content":"hi"}]')
    expect(localStorage.getItem(scopedKeys.sessionId)).toBe('durable-session-42')
    expect(localStorage.getItem(scopedKeys.activeDocument)).toBe('{"id":"doc-42"}')
    expect(localStorage.getItem(scopedKeys.pdfViewerSession)).toBe('{"documentId":"doc-42"}')

    expect(vi.mocked(global.fetch)).not.toHaveBeenCalled()
  })

  it('does not repeat legacy chat cleanup on the periodic dev-mode auth refresh', async () => {
    vi.useFakeTimers()
    vi.stubEnv('VITE_DEV_MODE', 'true')

    Object.values(legacyChatStorageKeys).forEach((key) => {
      localStorage.setItem(key, `${key}-value`)
    })

    const removeItemSpy = vi.spyOn(Storage.prototype, 'removeItem')

    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    )

    await act(async () => {
      await Promise.resolve()
    })

    expect(removeItemSpy.mock.calls.map(([key]) => key)).toEqual(Object.values(legacyChatStorageKeys))

    await act(async () => {
      vi.advanceTimersByTime(5 * 60 * 1000)
      await Promise.resolve()
    })

    expect(removeItemSpy.mock.calls.map(([key]) => key)).toEqual(Object.values(legacyChatStorageKeys))
    expect(vi.mocked(global.fetch)).not.toHaveBeenCalled()

    removeItemSpy.mockRestore()
  })

  it('does not allow runtime configuration to enable the auth bypass', async () => {
    vi.stubEnv('VITE_DEV_MODE', 'false')
    window[RUNTIME_CONFIG_GLOBAL] = { VITE_DEV_MODE: 'true' }
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 401 }))

    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    )

    expect(screen.getByTestId('auth-status')).toHaveTextContent('anonymous')
    await waitFor(() => {
      expect(vi.mocked(global.fetch)).toHaveBeenCalledWith('/api/users/me', expect.any(Object))
    })
  })

  it.each(['empty', 'session-only', 'complete'])(
    'does not create conversations or clear chat state during repeated production auth checks (%s cache)',
    async (cacheState) => {
      vi.useFakeTimers()
      vi.stubEnv('VITE_DEV_MODE', 'false')
      const keys = getChatLocalStorageKeys('curator-1')
      if (cacheState !== 'empty') localStorage.setItem(keys.sessionId, 'existing-session')
      if (cacheState === 'complete') {
        localStorage.setItem(keys.messages, JSON.stringify({
          session_id: 'existing-session',
          messages: [{ id: 'message-1', role: 'user', content: 'Keep this', timestamp: new Date().toISOString() }],
        }))
      }
      const originalSession = localStorage.getItem(keys.sessionId)
      const originalMessages = localStorage.getItem(keys.messages)
      vi.mocked(global.fetch).mockImplementation(async (url) => {
        if (String(url) === '/api/users/me') {
          return new Response(JSON.stringify({ auth_sub: 'curator-1', email: 'curator@example.org' }))
        }
        // Reproduce the old trigger: durable history exists regardless of local cache.
        return new Response(JSON.stringify({ total_sessions: 1053 }))
      })

      render(<AuthProvider><AuthProbe /></AuthProvider>)
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      for (let poll = 0; poll < 3; poll += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60 * 1000) })
      }

      expect(screen.getByTestId('auth-status')).toHaveTextContent('authenticated')
      expect(vi.mocked(global.fetch)).toHaveBeenCalledTimes(4)
      expect(vi.mocked(global.fetch).mock.calls.every(([url, options]) =>
        String(url) === '/api/users/me' && options?.method === 'GET',
      )).toBe(true)
      expect(localStorage.getItem(keys.sessionId)).toBe(originalSession)
      expect(localStorage.getItem(keys.messages)).toBe(originalMessages)
    },
  )

  it('marks initial 503 as unavailable without throwing and preserves session on polling 503', async () => {
    vi.useFakeTimers()
    vi.stubEnv('VITE_DEV_MODE', 'false')

    vi.mocked(global.fetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'Authentication provider unavailable' }), { status: 503 }),
    )

    const { unmount } = render(<AuthProvider><AuthProbe /></AuthProvider>)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })

    expect(screen.getByTestId('auth-status')).toHaveTextContent('anonymous')
    expect(screen.getByTestId('auth-loading')).toHaveTextContent('ready')
    expect(screen.getByTestId('auth-unavailable')).toHaveTextContent('unavailable')
    unmount()

    vi.mocked(global.fetch)
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ auth_sub: 'curator-1', email: 'curator@example.org' }), { status: 200 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Authentication provider unavailable' }), { status: 503 }),
      )

    render(<AuthProvider><AuthProbe /></AuthProvider>)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.getByTestId('auth-status')).toHaveTextContent('authenticated')
    expect(screen.getByTestId('auth-unavailable')).toHaveTextContent('available')

    await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60 * 1000) })
    expect(screen.getByTestId('auth-status')).toHaveTextContent('authenticated')
    expect(screen.getByTestId('auth-user')).toHaveTextContent('curator-1')
  })

  it('resets chat route preference state on in-place user change and 401 without disrupting same-user refreshes', async () => {
    vi.useFakeTimers()
    vi.stubEnv('VITE_DEV_MODE', 'false')
    resetChatRoutePreferenceState()

    let resolveCurator1Pref!: (value: Response) => void
    let authChecks = 0
    vi.mocked(global.fetch).mockImplementation(async (url) => {
      if (String(url) === '/api/users/me') {
        authChecks += 1
        if (authChecks <= 2) {
          return new Response(JSON.stringify({ auth_sub: 'curator-1', email: 'c1@example.org' }), { status: 200 })
        }
        if (authChecks === 3) {
          return new Response(JSON.stringify({ auth_sub: 'curator-2', email: 'c2@example.org' }), { status: 200 })
        }
        return new Response(null, { status: 401 })
      }
      if (String(url) === '/api/users/me/chat-route-preference') {
        return new Promise<Response>((resolve) => { resolveCurator1Pref = resolve })
      }
      return new Response(JSON.stringify({}), { status: 200 })
    })

    const listenerCurator1 = vi.fn()
    const listenerCurator2 = vi.fn()
    let unsubscribeCurator1: (() => void) | null = null
    let unsubscribeCurator2: (() => void) | null = null

    try {
      render(<AuthProvider><AuthProbe /></AuthProvider>)
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getByTestId('auth-user')).toHaveTextContent('curator-1')

      unsubscribeCurator1 = subscribeChatRoutePreference('curator-1', listenerCurator1)
      const generationAfterLogin = getChatRoutePreferenceAuthGeneration()
      const pendingCurator1Pref = fetchChatRoutePreference('curator-1')

      // Same-user periodic refresh preserves auth generation and in-flight preference deduplication.
      await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60 * 1000) })
      expect(screen.getByTestId('auth-user')).toHaveTextContent('curator-1')
      expect(getChatRoutePreferenceAuthGeneration()).toBe(generationAfterLogin)
      expect(fetchChatRoutePreference('curator-1')).toBe(pendingCurator1Pref)

      // In-place account change resets preference state so stale reads cannot notify subscribers.
      await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60 * 1000) })
      expect(screen.getByTestId('auth-user')).toHaveTextContent('curator-2')
      const generationAfterSwitch = getChatRoutePreferenceAuthGeneration()
      expect(generationAfterSwitch).toBe(generationAfterLogin + 1)

      unsubscribeCurator2 = subscribeChatRoutePreference('curator-2', listenerCurator2)
      resolveCurator1Pref(new Response(JSON.stringify({
        mode: 'agent',
        agent_id: 'agent-1',
        flow_id: null,
        status: 'available',
        target: {
          id: 'agent-1',
          kind: 'agent',
          display_name: 'Curator One Agent',
          description: null,
          category: null,
          available: true,
        },
      }), { status: 200 }))
      await pendingCurator1Pref
      expect(listenerCurator1).not.toHaveBeenCalled()
      expect(listenerCurator2).not.toHaveBeenCalled()

      // Subsequent 401 also advances auth generation.
      await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60 * 1000) })
      expect(screen.getByTestId('auth-status')).toHaveTextContent('anonymous')
      expect(getChatRoutePreferenceAuthGeneration()).toBe(generationAfterSwitch + 1)
    } finally {
      unsubscribeCurator1?.()
      unsubscribeCurator2?.()
    }
  })
})
