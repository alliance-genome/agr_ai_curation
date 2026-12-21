import { beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import ChatComposer from '@/components/Chat/ChatComposer'
import ChatDefault from './ChatDefault'
import {
  ChatRoutePreferenceApiError,
  type ChatRoutePreference,
  type ChatRouteTarget,
} from '@/services/chatRoutePreferenceService'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { uid: 'user-1' } }),
}))

const service = vi.hoisted(() => ({
  fetchChatRoutePreference: vi.fn(),
  fetchChatRouteTargets: vi.fn(),
  saveChatRoutePreference: vi.fn(),
  clearChatRoutePreference: vi.fn(),
}))

vi.mock('@/services/chatRoutePreferenceService', async () => {
  const actual = await vi.importActual<typeof import('@/services/chatRoutePreferenceService')>(
    '@/services/chatRoutePreferenceService',
  )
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
const flow: ChatRouteTarget = {
  id: 'flow-1',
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

function renderPreferences(withComposer = false) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      {withComposer && (
        <ChatComposer
          textareaRef={{ current: null }}
          inputMessage="My draft"
          isLoading={false}
          onInputChange={vi.fn()}
          onKeyPress={vi.fn()}
          onSendMessage={vi.fn()}
        />
      )}
      <ChatDefault />
    </QueryClientProvider>,
  )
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
    service.fetchChatRoutePreference.mockResolvedValue(automatic)
    service.fetchChatRouteTargets.mockResolvedValue([agent, flow])
    service.saveChatRoutePreference.mockImplementation(async (update) =>
      update.mode === 'agent' ? agentPreference : flowPreference,
    )
    service.clearChatRoutePreference.mockResolvedValue(automatic)
  })

  it('shows the saved agent above the input and clears both views with one click', async () => {
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    renderPreferences(true)
    expect(await screen.findByText('Agent · Ontology Curator')).toBeInTheDocument()
    expect(service.fetchChatRoutePreference).toHaveBeenCalledTimes(1)
    await userEvent.click(screen.getByRole('button', { name: 'Switch to Automatic' }))
    expect(service.clearChatRoutePreference).toHaveBeenCalledTimes(1)
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByText('Agent · Ontology Curator')).not.toBeInTheDocument()
    expect(screen.getByDisplayValue('My draft')).toBeInTheDocument()
  })

  it('reflects confirmed Tools changes in the composer and keeps a failed reset visible', async () => {
    renderPreferences(true)
    await chooseMode('Flow')
    expect(screen.queryByText('Switch to Automatic')).not.toBeInTheDocument()
    await chooseTarget('Paper Review')
    expect(await screen.findByText('Flow · Paper Review')).toBeInTheDocument()
    service.clearChatRoutePreference.mockRejectedValueOnce(new Error('server error'))
    await userEvent.click(screen.getByRole('button', { name: 'Switch to Automatic' }))
    expect(await screen.findByText(/couldn't clear your chat default/i)).toBeInTheDocument()
    expect(screen.getByText('Flow · Paper Review')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Automatic' }))
    await waitFor(() => expect(screen.queryByText('Switch to Automatic')).not.toBeInTheDocument())
  })

  it('shows initial loading and the confirmed summary', async () => {
    let resolve!: (value: ChatRoutePreference) => void
    service.fetchChatRoutePreference.mockReturnValue(new Promise((done) => { resolve = done }))
    renderPreferences()
    expect(screen.getByLabelText('Loading chat default')).toBeInTheDocument()
    resolve(automatic)
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('keeps modes exclusive and does not persist Agent before a target is selected', async () => {
    renderPreferences()
    await chooseMode('Agent')
    expect(screen.getByRole('button', { name: 'Agent' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Automatic' })).toHaveAttribute('aria-pressed', 'false')
    expect(service.saveChatRoutePreference).not.toHaveBeenCalled()
    expect(screen.getByLabelText('Choose agent')).toBeInTheDocument()
  })

  it('searches safe summary fields and saves one complete agent preference atomically', async () => {
    renderPreferences()
    await chooseMode('Agent')
    await chooseTarget('Ontology Curator')
    await waitFor(() => expect(service.saveChatRoutePreference).toHaveBeenCalledWith({
      mode: 'agent', agent_id: 'ontology-agent', flow_id: null,
    }))
    expect(await screen.findByText('Current: Agent · Ontology Curator')).toBeInTheDocument()
    expect(screen.getByText('Saved: Agent · Ontology Curator')).toBeInTheDocument()
  })

  it('reveals only flow targets in Flow mode and persists a complete flow preference', async () => {
    renderPreferences()
    await chooseMode('Flow')
    const input = await screen.findByRole('combobox')
    await userEvent.click(input)
    expect(screen.queryByRole('option', { name: /Ontology Curator/i })).not.toBeInTheDocument()
    await userEvent.click(await screen.findByRole('option', { name: /Paper Review/i }))
    await waitFor(() => expect(service.saveChatRoutePreference).toHaveBeenCalledWith({
      mode: 'flow', agent_id: null, flow_id: 'flow-1',
    }))
  })

  it('clears a confirmed selection back to Automatic', async () => {
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    renderPreferences()
    await userEvent.click(await screen.findByRole('button', { name: 'Automatic' }))
    await waitFor(() => expect(service.clearChatRoutePreference).toHaveBeenCalledTimes(1))
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('prevents double submission while a save is in progress', async () => {
    service.clearChatRoutePreference.mockReturnValue(new Promise(() => {}))
    service.fetchChatRoutePreference.mockResolvedValue(agentPreference)
    renderPreferences()
    const automaticButton = await screen.findByRole('button', { name: 'Automatic' })
    await userEvent.click(automaticButton)
    expect(screen.getByText('Saving chat default…')).toBeInTheDocument()
    expect(automaticButton).toBeDisabled()
    expect(service.clearChatRoutePreference).toHaveBeenCalledTimes(1)
  })

  it('restores confirmed state on save failure and offers a retry', async () => {
    service.saveChatRoutePreference.mockRejectedValueOnce(new Error('server error'))
      .mockResolvedValueOnce(agentPreference)
    renderPreferences()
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
    renderPreferences()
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
    renderPreferences()
    expect(await screen.findByText(/saved flow is no longer available/i)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic' })).toBeEnabled()
    expect(screen.getByLabelText('Choose flow')).toBeInTheDocument()
  })

  it('handles an empty authorized list and a search with no matches', async () => {
    service.fetchChatRouteTargets.mockResolvedValue([agent])
    renderPreferences()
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
    renderPreferences()
    await chooseMode('Agent')
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load chat default choices.')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(service.fetchChatRouteTargets).toHaveBeenCalledTimes(2))
    expect(await screen.findByLabelText('Choose agent')).toBeEnabled()
  })

  it('shows picker loading without implying that a save is underway', async () => {
    service.fetchChatRouteTargets.mockReturnValue(new Promise(() => {}))
    renderPreferences()
    await chooseMode('Agent')
    expect(await screen.findByRole('progressbar')).toBeInTheDocument()
    expect(screen.queryByText('Saving chat default…')).not.toBeInTheDocument()
  })

  it('offers a retry when the confirmed preference cannot be loaded', async () => {
    service.fetchChatRoutePreference.mockRejectedValueOnce(new Error('Could not load your chat default.'))
      .mockResolvedValueOnce(automatic)
    renderPreferences()
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your chat default.')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Current: Automatic routing')).toBeInTheDocument()
  })

  it('opens keyboard-accessible durable help with all required guidance', async () => {
    renderPreferences()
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
})
