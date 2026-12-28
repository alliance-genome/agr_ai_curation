import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import ChatDefault from './ChatDefault'
import {
  ChatRoutePreferenceApiError,
  publishChatRoutePreference,
  resetChatRoutePreferenceState,
  type ChatRoutePreference,
  type ChatRouteTarget,
} from '@/services/chatRoutePreferenceService'

const mockAuthState = vi.hoisted(() => ({
  user: { uid: 'user-1', email: 'curator@example.org' } as { uid: string; email?: string } | null,
}))

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => mockAuthState,
}))

const service = vi.hoisted(() => ({
  fetchChatRoutePreference: vi.fn(),
  fetchChatRouteTargets: vi.fn(),
  saveChatRoutePreference: vi.fn(),
  clearChatRoutePreference: vi.fn(),
}))

const actualServiceHolder = vi.hoisted(() => ({
  current: null as null | typeof import('@/services/chatRoutePreferenceService'),
}))

vi.mock('@/services/chatRoutePreferenceService', async () => {
  const actual = await vi.importActual<typeof import('@/services/chatRoutePreferenceService')>(
    '@/services/chatRoutePreferenceService',
  )
  actualServiceHolder.current = actual
  return { ...actual, ...service }
})

const agent: ChatRouteTarget = {
  id: 'ontology-agent',
  kind: 'agent',
  display_name: 'Ontology Curator',
  description: 'Reviews ontology annotations',
  category: 'Curation',
  available: true,
}
const FLOW_ONE_ID = '11111111-1111-4111-8111-111111111111'

const flow: ChatRouteTarget = {
  id: FLOW_ONE_ID,
  kind: 'flow',
  display_name: 'Paper Review',
  description: 'Reviews a paper',
  category: null,
  available: true,
}
const automatic: ChatRoutePreference = {
  mode: 'automatic', agent_id: null, flow_id: null, status: 'available', target: null,
}
const agentPreference: ChatRoutePreference = {
  mode: 'agent', agent_id: agent.id, flow_id: null, status: 'available', target: agent,
}
const flowPreference: ChatRoutePreference = {
  mode: 'flow', agent_id: null, flow_id: flow.id, status: 'available', target: flow,
}

async function chooseMode(name: 'Agent' | 'Flow') {
  await userEvent.click(await screen.findByRole('button', { name }))
}

async function chooseTarget(name: string) {
  const input = await screen.findByRole('combobox')
  await userEvent.click(input)
  await userEvent.type(input, name.slice(0, 4))
  await userEvent.click(await screen.findByRole('option', { name: new RegExp(name, 'i') }))
}

describe('ChatDefault', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(global.fetch).mockReset()
    resetChatRoutePreferenceState()
    mockAuthState.user = { uid: 'user-1', email: 'curator@example.org' }
    service.fetchChatRoutePreference.mockResolvedValue(automatic)
    service.fetchChatRouteTargets.mockResolvedValue([agent, flow])
    service.saveChatRoutePreference.mockImplementation(async (_userId, update) =>
      update.mode === 'agent' ? agentPreference : flowPreference,
    )
    service.clearChatRoutePreference.mockResolvedValue(automatic)
  })

  it('shows initial loading and the confirmed summary', async () => {
    let resolve!: (value: ChatRoutePreference) => void
    service.fetchChatRoutePreference.mockReturnValue(new Promise((done) => { resolve = done }))
    render(<ChatDefault />)
    expect(screen.getByLabelText('Loading chat default')).toBeInTheDocument()
    resolve(automatic)
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('keeps modes exclusive and does not persist Agent before a target is selected', async () => {
    render(<ChatDefault />)
    await chooseMode('Agent')
    expect(screen.getByRole('button', { name: 'Agent' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'false')
    expect(service.saveChatRoutePreference).not.toHaveBeenCalled()
    expect(screen.getByLabelText('Choose agent')).toBeInTheDocument()
  })

  it('searches safe summary fields and saves one complete agent preference atomically', async () => {
    render(<ChatDefault />)
    await chooseMode('Agent')
    await chooseTarget('Ontology Curator')
    await waitFor(() => expect(service.saveChatRoutePreference).toHaveBeenCalledWith('user-1', {
      mode: 'agent', agent_id: 'ontology-agent', flow_id: null,
    }))
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
    expect(screen.getByText('Saved: Agent · Ontology Curator')).toBeInTheDocument()
  })

  it('reveals only flow targets in Flow mode and persists a complete flow preference', async () => {
    render(<ChatDefault />)
    await chooseMode('Flow')
    const input = await screen.findByRole('combobox')
    await userEvent.click(input)
    expect(screen.queryByRole('option', { name: /Ontology Curator/i })).not.toBeInTheDocument()
    await userEvent.click(await screen.findByRole('option', { name: /Paper Review/i }))
    await waitFor(() => expect(service.saveChatRoutePreference).toHaveBeenCalledWith('user-1', {
      mode: 'flow', agent_id: null, flow_id: FLOW_ONE_ID,
    }))
  })

  it('clears a confirmed selection back to Automatic', async () => {
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    render(<ChatDefault />)
    await userEvent.click(await screen.findByRole('button', { name: 'Automatic' }))
    await waitFor(() => expect(service.clearChatRoutePreference).toHaveBeenCalledTimes(1))
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('prevents double submission while a save is in progress', async () => {
    service.clearChatRoutePreference.mockReturnValue(new Promise(() => {}))
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    render(<ChatDefault />)
    const automaticButton = await screen.findByRole('button', { name: 'Automatic' })
    await userEvent.click(automaticButton)
    expect(screen.getByText('Saving chat default…')).toBeInTheDocument()
    expect(automaticButton).toBeDisabled()
    expect(service.clearChatRoutePreference).toHaveBeenCalledTimes(1)
  })

  it('restores confirmed state on save failure and offers a retry', async () => {
    service.saveChatRoutePreference.mockRejectedValueOnce(new Error('server error'))
      .mockResolvedValueOnce(agentPreference)
    render(<ChatDefault />)
    await chooseMode('Agent')
    await chooseTarget('Ontology Curator')
    expect(await screen.findByRole('alert')).toHaveTextContent('previous selection is still active')
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('Current: Automatic routing')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
  })

  it('removes a target rejected by server authorization and asks for a replacement', async () => {
    service.saveChatRoutePreference.mockRejectedValue(
      new ChatRoutePreferenceApiError('unavailable', 404),
    )
    render(<ChatDefault />)
    await chooseMode('Agent')
    await chooseTarget('Ontology Curator')
    expect(await screen.findByRole('alert')).toHaveTextContent('selection is no longer available')
    expect(screen.getByRole('alert')).toHaveTextContent('Choose another')
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument()
    await chooseMode('Agent')
    await userEvent.click(await screen.findByRole('combobox'))
    expect(await screen.findByText('No agents are available to you.')).toBeInTheDocument()
  })

  it('shows actionable stale or authorization-revoked selection guidance', async () => {
    service.fetchChatRoutePreference.mockResolvedValue({
      ...flowPreference,
      status: 'unavailable',
      target: { ...flow, available: false },
    })
    render(<ChatDefault />)
    expect(await screen.findByText(/saved flow is no longer available/i)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic' })).toBeEnabled()
    expect(screen.getByLabelText('Choose flow')).toBeInTheDocument()
  })

  it('handles an empty authorized list and a search with no matches', async () => {
    service.fetchChatRouteTargets.mockResolvedValue([agent])
    render(<ChatDefault />)
    await chooseMode('Flow')
    await userEvent.click(await screen.findByRole('combobox'))
    expect(await screen.findByText(/No flows are available to you yet.*Agent Studio/)).toBeInTheDocument()

    await chooseMode('Agent')
    const input = await screen.findByRole('combobox')
    await userEvent.type(input, 'unmatched')
    expect(await screen.findByText('No agents match “unmatched”. Try a name or category.')).toBeInTheDocument()
  })

  it('announces picker errors and retries loading choices', async () => {
    service.fetchChatRouteTargets.mockRejectedValueOnce(new Error('Could not load chat default choices.'))
      .mockResolvedValueOnce([agent])
    render(<ChatDefault />)
    await chooseMode('Agent')
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load chat default choices.')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(service.fetchChatRouteTargets).toHaveBeenCalledTimes(2))
    expect(await screen.findByLabelText('Choose agent')).toBeEnabled()
  })

  it('shows picker loading without implying that a save is underway', async () => {
    service.fetchChatRouteTargets.mockReturnValue(new Promise(() => {}))
    render(<ChatDefault />)
    await chooseMode('Agent')
    expect(await screen.findByRole('progressbar')).toBeInTheDocument()
    expect(screen.queryByText('Saving chat default…')).not.toBeInTheDocument()
  })

  it('offers a retry when the confirmed preference cannot be loaded', async () => {
    service.fetchChatRoutePreference.mockRejectedValueOnce(new Error('Could not load your chat default.'))
      .mockResolvedValueOnce(automatic)
    render(<ChatDefault />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your chat default.')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('opens keyboard-accessible durable help with all required guidance', async () => {
    render(<ChatDefault />)
    const help = await screen.findByRole('button', { name: 'About chat default' })
    help.focus()
    await userEvent.keyboard('{Enter}')
    const dialog = await screen.findByRole('dialog', { name: 'About chat default' })
    expect(dialog).toHaveTextContent('Your typed chat message remains the request')
    expect(dialog).toHaveTextContent('future chat requests')
    expect(dialog).toHaveTextContent('change or clear it at any time')
    expect(dialog).toHaveTextContent('does not grant access')
    await userEvent.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(help).toHaveFocus()
  })

  it('syncs live when chat composer switches the default back to Automatic', async () => {
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    render(<ChatDefault />)
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Agent' })).toHaveAttribute('aria-pressed', 'true')

    act(() => {
      publishChatRoutePreference('user-1', automatic)
    })

    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Agent' })).toHaveAttribute('aria-pressed', 'false')
  })

  it('clears confirmed preference and picker state on user change and ignores stale in-flight reads', async () => {
    const userBTarget: ChatRouteTarget = {
      id: 'user-b-agent',
      kind: 'agent',
      display_name: 'User B Agent',
      description: 'Only for user B',
      category: 'Curation',
      available: true,
    }
    let resolveUserATargets!: (value: ChatRouteTarget[]) => void
    let resolveUserBPreference!: (value: ChatRoutePreference) => void
    service.fetchChatRoutePreference
      .mockResolvedValueOnce(agentPreference)
      .mockReturnValueOnce(new Promise<ChatRoutePreference>((done) => { resolveUserBPreference = done }))
    service.fetchChatRouteTargets
      .mockReturnValueOnce(new Promise<ChatRouteTarget[]>((done) => { resolveUserATargets = done }))
      .mockResolvedValueOnce([userBTarget])

    const { rerender } = render(<ChatDefault />)
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
    const input = await screen.findByRole('combobox')
    await userEvent.type(input, 'Onto')
    expect(input).toHaveValue('Onto')

    // Switch authenticated user while user-1's targets request is still pending.
    mockAuthState.user = { uid: 'user-2', email: 'other@example.org' }
    rerender(<ChatDefault />)

    expect(screen.getByLabelText('Loading chat default')).toBeInTheDocument()
    expect(screen.queryByText('Current: Agent · Ontology Curator')).not.toBeInTheDocument()

    // User 1's stale targets response must not populate user 2's picker.
    await act(async () => {
      resolveUserATargets([agent])
    })

    // User 1's published mutation must not leak into user 2's view.
    act(() => {
      publishChatRoutePreference('user-1', agentPreference)
    })
    expect(screen.getByLabelText('Loading chat default')).toBeInTheDocument()

    await act(async () => {
      resolveUserBPreference(automatic)
    })

    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'true')

    await chooseMode('Agent')
    const userBInput = await screen.findByRole('combobox')
    expect(userBInput).toHaveValue('')
    await userEvent.click(userBInput)
    expect(await screen.findByRole('option', { name: /User B Agent/i })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /Ontology Curator/i })).not.toBeInTheDocument()
  })

  it('ignores stale in-flight save completion when the authenticated user changes mid-save', async () => {
    let resolveUserASave!: (value: ChatRoutePreference) => void
    service.fetchChatRoutePreference
      .mockResolvedValueOnce(automatic)
      .mockResolvedValueOnce(flowPreference)
    service.saveChatRoutePreference.mockReturnValueOnce(
      new Promise<ChatRoutePreference>((done) => { resolveUserASave = done }),
    )

    const { rerender } = render(<ChatDefault />)
    await chooseMode('Agent')
    await chooseTarget('Ontology Curator')
    expect(screen.getByText('Saving chat default…')).toBeInTheDocument()

    mockAuthState.user = { uid: 'user-2', email: 'other@example.org' }
    rerender(<ChatDefault />)

    expect(await screen.findByText('Current: Flow · Paper Review')).toBeInTheDocument()
    expect(screen.queryByText('Saving chat default…')).not.toBeInTheDocument()

    await act(async () => {
      resolveUserASave(agentPreference)
    })

    expect(screen.getByText('Current: Flow · Paper Review')).toBeInTheDocument()
    expect(screen.queryByText(/Saved: Agent/)).not.toBeInTheDocument()
  })

  it('clears rendered preference and skips requests when authenticated user becomes null', async () => {
    service.fetchChatRoutePreference.mockResolvedValueOnce(agentPreference)
    const { rerender } = render(<ChatDefault />)
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()

    mockAuthState.user = null
    rerender(<ChatDefault />)

    expect(screen.queryByText('Current: Agent · Ontology Curator')).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(service.fetchChatRoutePreference).toHaveBeenCalledTimes(1)
  })

  it('rejects malformed 200 GET preference responses and recovers on retry', async () => {
    const actualService = actualServiceHolder.current!
    service.fetchChatRoutePreference.mockImplementation((userId: string) =>
      actualService.fetchChatRoutePreference(userId),
    )
    vi.mocked(global.fetch)
      .mockResolvedValueOnce(new Response(JSON.stringify({}), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))

    render(<ChatDefault />)

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your chat default.')
    expect(screen.queryByText('Current: Automatic routing')).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
  })

  it('preserves confirmed state and offers retry when 200 save or clear responses are malformed', async () => {
    const actualService = actualServiceHolder.current!
    const listener = vi.fn()
    const unsubscribe = actualService.subscribeChatRoutePreference('user-1', listener)

    service.saveChatRoutePreference.mockImplementation((userId, update) =>
      actualService.saveChatRoutePreference(userId, update),
    )
    service.clearChatRoutePreference.mockImplementation((userId) =>
      actualService.clearChatRoutePreference(userId),
    )
    service.fetchChatRouteTargets.mockImplementation(() => actualService.fetchChatRouteTargets())

    try {
      vi.mocked(global.fetch)
        .mockResolvedValueOnce(new Response(JSON.stringify({ targets: [agent, flow] }), { status: 200 }))
        .mockResolvedValueOnce(new Response(JSON.stringify({}), { status: 200 }))
        .mockResolvedValueOnce(new Response(JSON.stringify(agentPreference), { status: 200 }))
        .mockResolvedValueOnce(new Response(JSON.stringify({}), { status: 200 }))

      render(<ChatDefault />)
      expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()

      // Malformed 200 PUT keeps Automatic active and offers Try again without publishing.
      await chooseMode('Agent')
      await chooseTarget('Ontology Curator')
      expect(await screen.findByRole('alert')).toHaveTextContent('previous selection is still active')
      expect(screen.getByText('Current: Automatic routing')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'true')
      expect(listener).not.toHaveBeenCalled()

      // Retry succeeds with canonical agent preference.
      await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
      expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
      expect(listener).toHaveBeenCalledTimes(1)
      expect(listener).toHaveBeenLastCalledWith(agentPreference, 'mutation')

      // Malformed 200 DELETE preserves confirmed Agent preference without publishing.
      await userEvent.click(screen.getByRole('button', { name: 'Automatic' }))
      expect(await screen.findByRole('alert')).toHaveTextContent('previous selection is still active')
      expect(screen.getByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Agent' })).toHaveAttribute('aria-pressed', 'true')
      expect(listener).toHaveBeenCalledTimes(1)
    } finally {
      unsubscribe()
    }
  })

  it('surfaces a retryable picker error when 200 target responses are malformed', async () => {
    const actualService = actualServiceHolder.current!
    service.fetchChatRouteTargets.mockImplementation(() => actualService.fetchChatRouteTargets())
    vi.mocked(global.fetch)
      .mockResolvedValueOnce(new Response(JSON.stringify({}), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ targets: [agent] }), { status: 200 }))

    render(<ChatDefault />)
    await chooseMode('Agent')
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load chat default choices.')

    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByLabelText('Choose agent')).toBeEnabled()
  })
})
