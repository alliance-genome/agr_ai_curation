import { MAIN_FILE_ID, singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import type { ComponentProps, ReactNode } from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider } from '@mui/material/styles'
import { getChatLocalStorageKeys, getChatRenderCacheKeys } from '@/lib/chatCacheKeys'
import {
  publishChatRoutePreference,
  resetChatRoutePreferenceState,
  type ChatRoutePreference,
} from '@/services/chatRoutePreferenceService'
import { CHAT_RUN_TERMINAL_EVENT } from '@/hooks/useChatStream'
import ChatDefault from '@/components/RightPanel/Tools/ChatDefault'
import { createAppTheme, type ThemeMode } from '@/theme'
import { buildRestorableChatMessages } from '@/services/chatHistoryApi'
import Chat from '../../components/Chat'

const mockNavigate = vi.fn()
const openCurationWorkspaceMock = vi.fn()
const emitGlobalToastMock = vi.fn()
const mockAuthState = {
  user: { uid: 'user-1', email: 'curator@example.org' },
}

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom')
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  }
})

vi.mock('@/features/curation/navigation/openCurationWorkspace', () => ({
  openCurationWorkspace: (options: unknown) => openCurationWorkspaceMock(options),
}))

vi.mock('@/lib/globalNotifications', () => ({
  emitGlobalToast: (detail: unknown) => emitGlobalToastMock(detail),
}))

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => mockAuthState,
}))

const chatStorageKeys = getChatLocalStorageKeys('user-1')
const alternateChatStorageKeys = getChatLocalStorageKeys('user-2')

const CURATION_DB_WARNING =
  'Curation database connection lost - all database queries unavailable'

const AUTOMATIC_CHAT_ROUTE_PREFERENCE: ChatRoutePreference = {
  mode: 'automatic',
  agent_id: null,
  flow_id: null,
  status: 'available',
  target: null,
}

function automaticChatRoutePreferenceResponse(): Response {
  return {
    ok: true,
    status: 200,
    json: async () => AUTOMATIC_CHAT_ROUTE_PREFERENCE,
  } as Response
}

function mockChatFetch(options?: {
  curationDbStatus?: string
  weaviateStatus?: string
  rejectHealth?: boolean
  prepPreview?: {
    ready: boolean
    summary_text: string
    candidate_count: number
    unscoped_candidate_count: number
    preparable_candidate_count: number
    extraction_result_count: number
    conversation_message_count: number
    adapter_keys: string[]
    discussed_adapter_keys: string[]
    blocking_reasons: string[]
  }
  prepRun?: {
    summary_text: string
    document_id: string
    candidate_count: number
    warnings: string[]
    processing_notes: string[]
    adapter_keys: string[]
    prepared_sessions: Array<{
      session_id: string
      adapter_key: string
      created: boolean
    }>
  }
  prepRunResponse?: Response
  chatRoutePreference?: ChatRoutePreference
  chatRoutePreferenceResponse?: Response
  clearChatRouteResponse?: Response
  activeDocument?: {
    id: string
    filename?: string | null
  }
}) {
  const {
    curationDbStatus = 'connected',
    weaviateStatus = 'connected',
    rejectHealth = false,
    prepPreview,
    prepRun,
    prepRunResponse,
    chatRoutePreference,
    chatRoutePreferenceResponse,
    clearChatRouteResponse,
    activeDocument,
  } = options ?? {}

  vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)

    if (url === '/health/deep') {
      if (rejectHealth) {
        throw new Error('health fetch failed')
      }

      return {
        ok: true,
        json: async () => ({
          services: {
            weaviate: weaviateStatus,
            curation_db: curationDbStatus,
          },
        }),
      } as Response
    }

    if (url.startsWith('/api/curation-workspace/prep/preview')) {
      return {
        ok: true,
        json: async () => prepPreview ?? {
          ready: false,
          summary_text: 'No candidate annotations are available from this chat yet.',
          candidate_count: 0,
          unscoped_candidate_count: 0,
          preparable_candidate_count: 0,
          extraction_result_count: 0,
          conversation_message_count: 0,
          adapter_keys: [],
          discussed_adapter_keys: [],
          blocking_reasons: [
            'No candidate annotations are available from this chat yet.',
          ],
        },
      } as Response
    }

    if (url === '/api/curation-workspace/prep' && init?.method === 'POST') {
      if (prepRunResponse) {
        return prepRunResponse
      }
      return {
        ok: true,
        json: async () => prepRun ?? {
          summary_text: 'Prepared 1 candidate annotation for curation review.',
          document_id: 'doc-1',
          candidate_count: 1,
          warnings: [],
          processing_notes: [],
          adapter_keys: ['disease'],
          prepared_sessions: [],
        },
      } as Response
    }

    if (url === '/api/users/me/chat-route-preference') {
      if (init?.method === 'DELETE') {
        if (clearChatRouteResponse) {
          return clearChatRouteResponse
        }
        return automaticChatRoutePreferenceResponse()
      }
      if (chatRoutePreferenceResponse) {
        return chatRoutePreferenceResponse
      }
      return {
        ok: true,
        status: 200,
        json: async () => chatRoutePreference ?? AUTOMATIC_CHAT_ROUTE_PREFERENCE,
      } as Response
    }

    if (url === '/api/users/me/chat-route-targets') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          targets: chatRoutePreference?.target ? [chatRoutePreference.target] : [],
        }),
      } as Response
    }

    if (url === '/api/chat/document') {
      return {
        ok: true,
        json: async () => activeDocument
          ? {
              active: true,
              document: activeDocument,
            }
          : {
              active: false,
              document: null,
            },
      } as Response
    }

    if (activeDocument && url === `/api/pdf-viewer/documents/${activeDocument.id}`) {
      return {
        ok: true,
        json: async () => ({
          filename: activeDocument.filename ?? `${activeDocument.id}.pdf`,
          page_count: 7,
        }),
      } as Response
    }

    if (activeDocument && url === `/api/pdf-viewer/documents/${activeDocument.id}/files`) {
      return {
        ok: true,
        json: async () => ({
          document_id: activeDocument.id,
          files: [singleMainPdfFile({
            documentId: activeDocument.id,
            displayName: activeDocument.filename ?? `${activeDocument.id}.pdf`,
            pageCount: 7,
          })],
        }),
      } as Response
    }

    return {
      ok: true,
      json: async () => ({}),
    } as Response
  })
}

function createDeferredResponse() {
  let resolve!: (response: Response) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<Response>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })

  return {
    promise,
    resolve,
    reject,
  }
}

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  })
}

function renderWithQueryClient(ui: ReactNode, queryClient = createTestQueryClient()) {
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      {children}
    </QueryClientProvider>
  )
  return render(ui, { wrapper: Wrapper })
}

function renderChat(
  props?: Partial<ComponentProps<typeof Chat>>,
  options?: { themeMode?: ThemeMode },
) {
  const sendMessage = props?.sendMessage ?? vi.fn().mockResolvedValue(undefined)
  const mergedProps: ComponentProps<typeof Chat> = {
    sessionId: 'session-1',
    events: [],
    eventStreamVersion: 0,
    processedEventCount: 0,
    isLoading: false,
    sendMessage,
    markEventsProcessed: vi.fn(),
    onSessionChange: vi.fn(),
    ...props,
  }
  const chat = (
    <MemoryRouter>
      <Chat {...mergedProps} />
    </MemoryRouter>
  )
  const renderedChat = options?.themeMode ? (
    <ThemeProvider theme={createAppTheme(options.themeMode)}>
      {chat}
    </ThemeProvider>
  ) : chat

  return {
    ...renderWithQueryClient(renderedChat),
    sendMessage,
  }
}

describe('Chat persistence', () => {
  beforeEach(() => {
    mockAuthState.user = { uid: 'user-1', email: 'curator@example.org' }
    localStorage.clear()
    Element.prototype.scrollIntoView = vi.fn()
    mockNavigate.mockReset()
    openCurationWorkspaceMock.mockReset()
    emitGlobalToastMock.mockReset()
    mockChatFetch()
    vi.useRealTimers()
  })

  it('shows the empty invitation only while idle, including before the first flow output', () => {
    const idle = renderChat({ sessionId: 'session-1', isLoading: false })
    expect(screen.getByText('Ask a question to get started...')).toBeInTheDocument()
    idle.unmount()
    const running = renderChat({ sessionId: 'session-1', isLoading: true })
    expect(screen.queryByText('Ask a question to get started...')).not.toBeInTheDocument()
    expect(screen.getByText('Working on your request…')).toBeInTheDocument()
    running.unmount()
    renderChat({ sessionId: 'session-1', isLoading: false })
    expect(screen.getByText('Ask a question to get started...')).toBeInTheDocument()
  })

  it('persists pending chat data on unmount and restores it on remount', async () => {
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    const { unmount, sendMessage } = renderChat({ sessionId: 'session-1' })

    const input = screen.getByPlaceholderText('Type your message...')
    fireEvent.change(input, { target: { value: 'Persist me across navigation' } })
    fireEvent.keyPress(input, { key: 'Enter', code: 'Enter', charCode: 13 })

    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith(
        'Persist me across navigation',
        'session-1',
        expect.objectContaining({
          turnId: expect.any(String),
        }),
      )
    })

    // Simulate navigating away from Home before debounce timer naturally fires.
    unmount()

    const storedRaw = localStorage.getItem(chatStorageKeys.messages)
    expect(storedRaw).not.toBeNull()
    const stored = JSON.parse(storedRaw || '{}')
    expect(stored.session_id).toBe('session-1')
    expect(stored.messages).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          role: 'user',
          content: 'Persist me across navigation',
        }),
      ])
    )

    renderChat({ sessionId: 'session-1' })

    expect(screen.getByText('Persist me across navigation')).toBeInTheDocument()
  })

  it('does not replay retained stream deltas over restored assistant content after remount', async () => {
    const markEventsProcessed = vi.fn()
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            id: 'assistant-turn-1',
            role: 'assistant',
            content: 'foo',
            timestamp: new Date().toISOString(),
            turnId: 'turn-1',
          },
        ],
      }),
    )

    renderChat({
      sessionId: 'session-1',
      eventStreamVersion: 4,
      processedEventCount: 1,
      markEventsProcessed,
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-1',
          content: 'foo',
          timestamp: new Date().toISOString(),
        },
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-1',
          content: 'bar',
          timestamp: new Date().toISOString(),
        },
      ],
    })

    expect(await screen.findByText('foobar')).toBeInTheDocument()
    expect(screen.queryByText('foofoo')).not.toBeInTheDocument()
    expect(markEventsProcessed).toHaveBeenCalledWith(4, 2)
  })

  it('reconciles a durable full-answer replay without duplicating partial text', async () => {
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [{
          id: 'assistant-turn-recover',
          role: 'assistant',
          content: 'part',
          timestamp: new Date().toISOString(),
          turnId: 'turn-recover',
        }],
      }),
    )

    renderChat({
      sessionId: 'session-1',
      eventStreamVersion: 5,
      processedEventCount: 0,
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-recover',
          content: 'partial answer',
          observer_reconcile: true,
        },
        {
          type: 'turn_completed',
          session_id: 'session-1',
          turn_id: 'turn-recover',
        },
      ],
    })

    expect(await screen.findByText('partial answer')).toBeInTheDocument()
    expect(screen.queryByText('partpartial answer')).not.toBeInTheDocument()
  })

  it('advances past stale-only events without rendering them', async () => {
    const markEventsProcessed = vi.fn()
    renderChat({
      sessionId: 'session-1',
      eventStreamVersion: 8,
      processedEventCount: 0,
      markEventsProcessed,
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'stale-session',
          turn_id: 'stale-turn',
          content: 'Stale session response.',
        },
      ],
    })

    await waitFor(() => {
      expect(markEventsProcessed).toHaveBeenCalledWith(8, 1)
    })
    expect(screen.queryByText('Stale session response.')).not.toBeInTheDocument()
  })

  it('advances a mixed-session batch and renders the current event only once', async () => {
    const markEventsProcessed = vi.fn()
    const events = [
      {
        type: 'TEXT_MESSAGE_CONTENT',
        session_id: 'stale-session',
        turn_id: 'stale-turn',
        content: 'Stale session response.',
      },
      {
        type: 'TEXT_MESSAGE_CONTENT',
        session_id: 'session-1',
        turn_id: 'current-turn',
        content: 'Current session response.',
      },
    ]
    const chat = (processedEventCount: number) => (
      <MemoryRouter>
        <Chat
          sessionId="session-1"
          events={events}
          eventStreamVersion={9}
          processedEventCount={processedEventCount}
          isLoading={false}
          sendMessage={vi.fn().mockResolvedValue(undefined)}
          markEventsProcessed={markEventsProcessed}
          onSessionChange={vi.fn()}
        />
      </MemoryRouter>
    )

    const view = renderWithQueryClient(chat(0))
    expect(await screen.findByText('Current session response.')).toBeInTheDocument()
    expect(screen.queryByText('Stale session response.')).not.toBeInTheDocument()
    expect(markEventsProcessed).toHaveBeenCalledWith(9, 2)

    view.rerender(chat(2))
    expect(screen.getAllByText('Current session response.')).toHaveLength(1)

    view.unmount()
    renderWithQueryClient(chat(2))
    expect(await screen.findAllByText('Current session response.')).toHaveLength(1)
    expect(screen.queryByText('Stale session response.')).not.toBeInTheDocument()
  })

  it('replaces streamed supervisor prose with ordered typed flow chat outputs', async () => {
    const { container } = renderChat({
      sessionId: 'session-1',
      eventStreamVersion: 5,
      processedEventCount: 0,
      events: [
        {
          type: 'RUN_STARTED',
          session_id: 'session-1',
          turn_id: 'turn-flow-1',
        },
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-flow-1',
          content: 'Raw supervisor prose that is not the flow result.',
        },
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-1',
          turn_id: 'turn-flow-1',
          details: {
            formatter_node_id: 'allele-chat',
            output: 'Allele branch answer.',
          },
        },
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-1',
          turn_id: 'turn-flow-1',
          details: {
            formatter_node_id: 'allele-chat',
            output: 'Allele branch answer.',
          },
        },
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-1',
          turn_id: 'turn-flow-1',
          details: {
            formatter_node_id: 'gene-chat',
            output: 'Gene branch answer.',
          },
        },
      ],
    })

    await waitFor(() => {
      expect(container.querySelector('.message-content')).toHaveTextContent(
        'Allele branch answer. Gene branch answer.',
      )
    })
    const renderedOutput = container.querySelector('.message-content')?.textContent ?? ''
    expect(renderedOutput).not.toContain('Raw supervisor prose that is not the flow result.')
    expect(renderedOutput.match(/Allele branch answer\./g)).toHaveLength(1)
  })

  it('renders independently shaped report tables once from one typed output', async () => {
    const report = '## Genes\n\n| Gene |\n| --- |\n| agrn |\n\n## Phenotypes\n\n| Observation | Evidence |\n| --- | --- |\n| Reported finding | Paper quote |'
    const outputEvent = {
      type: 'CHAT_OUTPUT_READY', session_id: 'session-1', turn_id: 'report-turn',
      details: { formatter_node_id: 'report', output: report },
    }
    const view = renderChat({
      sessionId: 'session-1', eventStreamVersion: 5, processedEventCount: 0,
      events: [
        { type: 'RUN_STARTED', session_id: 'session-1', turn_id: 'report-turn' },
        outputEvent, outputEvent,
      ],
    })
    await waitFor(() => expect(view.container.querySelector('.message-content')?.textContent).toBe(report))
    expect(view.container.querySelectorAll('.assistant-message')).toHaveLength(1)
    view.unmount()
    const restored = renderChat({ sessionId: 'session-1' })
    await waitFor(() => expect(restored.container.querySelector('.message-content')?.textContent).toBe(report))
    expect(restored.container.querySelectorAll('.assistant-message')).toHaveLength(1)
  })

  it('notes set-aside records under a chat table and keeps the note in the restored session (ALL-1561)', async () => {
    const table = '| Reagent |\n| --- |\n| anti-Plimsoll |'
    const view = renderChat({
      sessionId: 'session-1', eventStreamVersion: 5, processedEventCount: 0,
      events: [
        { type: 'RUN_STARTED', session_id: 'session-1', turn_id: 'set-aside-turn' },
        {
          type: 'CHAT_OUTPUT_READY', session_id: 'session-1', turn_id: 'set-aside-turn',
          details: {
            formatter_node_id: 'reagent-chat', output: table, flow_run_id: 'run-1', document_id: 'doc-1',
            set_aside: { included: 0, left_out: 2, included_keys: [] },
          },
        },
        {
          type: 'CHAT_OUTPUT_READY', session_id: 'session-1', turn_id: 'set-aside-turn',
          details: {
            formatter_node_id: 'stock-chat', output: 'Stock table', flow_run_id: 'run-1', document_id: null,
            set_aside: { included: 1, left_out: 0 },
          },
        },
      ],
    })
    expect(await screen.findByText('2 records set aside by review, not in this table')).toBeInTheDocument()
    expect(screen.getByText('1 record set aside by review, in this table')).toBeInTheDocument()
    // Only the table whose paper is known can open the viewer.
    expect(screen.getAllByRole('button', { name: 'View set-aside records for this table' })).toHaveLength(1)
    view.unmount()

    renderChat({ sessionId: 'session-1' })
    expect(await screen.findByText('2 records set aside by review, not in this table')).toBeInTheDocument()
    vi.mocked(global.fetch).mockResolvedValueOnce(new Response(JSON.stringify({
      flow_run_id: 'run-1', document_id: 'doc-1', set_aside_count: 0, results: [],
    })))
    fireEvent.click(screen.getByRole('button', { name: 'View set-aside records for this table' }))
    expect(await screen.findByText(/No set-aside records are waiting for this paper/)).toBeVisible()
    expect(global.fetch).toHaveBeenCalledWith(
      '/api/curation-workspace/flow-runs/run-1/set-aside-records?document_id=doc-1',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ included_keys: [] }) }),
    )
  })

  it('opens each server-restored table with its saved set-aside membership', async () => {
    const tables = [
      { output: 'First 🧪 table', content_end_utf16: 14, formatter_node_id: 'first', included_keys: ['first-key'] },
      { output: 'Second table', content_end_utf16: 28, formatter_node_id: 'second', included_keys: ['second-key'] },
    ]
    const messages = buildRestorableChatMessages([{
      message_id: 'summary', session_id: 'session-1', chat_kind: 'assistant_chat',
      role: 'flow', message_type: 'flow_summary', turn_id: 'turn', created_at: '2026-11-23T10:00:00Z',
      content: tables.map((table) => table.output).join('\n\n'),
      payload_json: { set_aside_notices: tables.map(({ content_end_utf16, formatter_node_id, included_keys }) => ({
        content_end_utf16, formatter_node_id, flow_run_id: 'run', document_id: 'doc',
        set_aside: { included: 1, left_out: 1, included_keys },
      })) },
    }])
    renderChat({ sessionId: 'session-1', restoredTranscript: { sessionId: 'session-1', messages } })

    for (const table of tables) {
      const group = (await screen.findByText(table.output)).parentElement!
      vi.mocked(global.fetch).mockResolvedValueOnce(new Response(JSON.stringify({
        flow_run_id: 'run', document_id: 'doc', set_aside_count: 0, results: [],
      })))
      fireEvent.click(within(group).getByRole('button', { name: 'View set-aside records for this table' }))
      expect(await screen.findByText(/No set-aside records are waiting for this paper/)).toBeVisible()
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/curation-workspace/flow-runs/run/set-aside-records?document_id=doc',
        expect.objectContaining({ method: 'POST', body: JSON.stringify({ included_keys: table.included_keys }) }),
      )
      fireEvent.click(screen.getByRole('button', { name: 'Close set-aside records' }))
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    }
  })

  it('restores an assistant table notice without a View button when the document ID is null', async () => {
    const messages = buildRestorableChatMessages([{
      message_id: 'assistant', session_id: 'session-1', chat_kind: 'assistant_chat',
      role: 'assistant', message_type: 'text', turn_id: 'turn', created_at: '2026-11-23T10:00:00Z',
      content: 'Table',
      payload_json: { set_aside_notices: [{
        content_end_utf16: 5, formatter_node_id: 'chat', flow_run_id: 'run', document_id: null,
        set_aside: { included: 0, left_out: 2 },
      }] },
    }])
    renderChat({ sessionId: 'session-1', restoredTranscript: { sessionId: 'session-1', messages } })

    const table = (await screen.findByText('Table')).parentElement!
    expect(within(table).getByText('2 records set aside by review, not in this table')).toBeVisible()
    expect(within(table).queryByRole('button', { name: 'View set-aside records for this table' })).toBeNull()
  })

  it('does not delete stored messages when session id mismatches', () => {
    localStorage.setItem(chatStorageKeys.sessionId, 'session-2')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            role: 'user',
            content: 'Old session message',
            timestamp: new Date().toISOString(),
          },
        ],
      })
    )

    renderChat({ sessionId: 'session-2' })

    expect(localStorage.getItem(chatStorageKeys.messages)).not.toBeNull()
  })

  it('replaces restored messages that have no displayable content and logs the missing data', () => {
    const missingContentSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            role: 'assistant',
            timestamp: new Date().toISOString(),
            turnId: 'turn-empty-1',
          },
        ],
      }),
    )

    renderChat({ sessionId: 'session-1' })

    expect(screen.getByText('[Message content unavailable]')).toBeInTheDocument()
    expect(missingContentSpy).toHaveBeenCalledWith(
      '[Chat] Restored message was missing display content:',
      expect.objectContaining({
        turnId: 'turn-empty-1',
      }),
    )
    missingContentSpy.mockRestore()
  })

  it('clears the previous user chat state before a user switch can persist it into the next namespace', async () => {
    vi.useFakeTimers()
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            role: 'user',
            content: 'User one message',
            timestamp: new Date().toISOString(),
          },
        ],
      }),
    )

    const sendMessage = vi.fn().mockResolvedValue(undefined)
    const onSessionChange = vi.fn()
    const view = renderWithQueryClient(
      <MemoryRouter>
        <Chat
          sessionId="session-1"
          events={[]}
          eventStreamVersion={0}
          processedEventCount={0}
          isLoading={false}
          sendMessage={sendMessage}
          markEventsProcessed={vi.fn()}
          onSessionChange={onSessionChange}
        />
      </MemoryRouter>,
    )

    expect(screen.getByText('User one message')).toBeInTheDocument()

    mockAuthState.user = { uid: 'user-2', email: 'other@example.org' }
    view.rerender(
      <MemoryRouter>
        <Chat
          sessionId="session-2"
          events={[]}
          eventStreamVersion={0}
          processedEventCount={0}
          isLoading={false}
          sendMessage={sendMessage}
          markEventsProcessed={vi.fn()}
          onSessionChange={onSessionChange}
        />
      </MemoryRouter>,
    )

    await vi.advanceTimersByTimeAsync(600)

    expect(screen.queryByText('User one message')).not.toBeInTheDocument()
    expect(localStorage.getItem(alternateChatStorageKeys.messages)).toBeNull()
    expect(localStorage.getItem(chatStorageKeys.messages)).not.toBeNull()
  })

  it('clears legacy generic review targets for restored evidence messages without curation metadata', async () => {
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            role: 'assistant',
            content: 'Legacy extraction output',
            timestamp: new Date().toISOString(),
            reviewAndCurateTarget: {
              documentId: 'doc-7',
              originSessionId: 'session-1',
            },
            evidenceRecords: [
              {
                entity: 'crb 11A22',
                verified_quote: 'Legacy unsupported evidence.',
                page: 1,
                section: 'Results and Discussion',
                chunk_id: 'chunk-legacy-1',
              },
            ],
          },
        ],
      }),
    )
    mockChatFetch({
      activeDocument: {
        id: 'doc-7',
        filename: 'doc-7.pdf',
      },
    })

    renderChat()

    fireEvent.click(await screen.findByRole('button', { name: 'crb 11A22 1' }))

    expect(
      await screen.findByText('Full evidence review with PDF highlighting →'),
    ).toBeInTheDocument()
    expect(screen.queryByText('Review & Curate')).not.toBeInTheDocument()
  })

  it('rehydrates a backend active document into local storage and the PDF viewer on mount', async () => {
    const listener = vi.fn()
    window.addEventListener('pdf-viewer-document-changed', listener as EventListener)

    try {
      mockChatFetch({
        activeDocument: {
          id: 'doc-7',
          filename: 'doc-7.pdf',
        },
      })

      renderChat()

      expect(await screen.findByRole('button', { name: 'Unload paper' })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Session details' }))
      expect(screen.getByText('doc-7.pdf')).toBeInTheDocument()

      await waitFor(() => {
        expect(listener).toHaveBeenCalled()
      })

      expect(localStorage.getItem(chatStorageKeys.activeDocument)).toContain('"id":"doc-7"')
      expect(localStorage.getItem(chatStorageKeys.pdfViewerSession)).toContain('"documentId":"doc-7"')

      const pdfEvent = listener.mock.calls.at(-1)?.[0] as CustomEvent
      expect(pdfEvent.detail).toMatchObject({
        documentId: 'doc-7',
        activeFileId: MAIN_FILE_ID,
      })
      expect(pdfEvent.detail.files[0]).toMatchObject({ display_name: 'doc-7.pdf', page_count: 7 })
    } finally {
      window.removeEventListener('pdf-viewer-document-changed', listener as EventListener)
    }
  })

  it('does not dispatch a late PDF restore after Chat unmounts', async () => {
    const listener = vi.fn()
    const detailResponse = createDeferredResponse()
    const urlResponse = createDeferredResponse()
    window.addEventListener('pdf-viewer-document-changed', listener as EventListener)

    try {
      vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
        const url = String(input)

        if (url === '/health/deep') {
          return {
            ok: true,
            json: async () => ({
              services: {
                weaviate: 'connected',
                curation_db: 'connected',
              },
            }),
          } as Response
        }

        if (url === '/api/chat/conversation') {
          return {
            ok: true,
            json: async () => ({
              is_active: true,
              memory_stats: {
                memory_sizes: {
                  short_term: { file_count: 1, size_mb: 0.1 },
                },
              },
            }),
          } as Response
        }

        if (url === '/api/chat/document') {
          return {
            ok: true,
            json: async () => ({
              active: true,
              document: {
                id: 'doc-late',
                filename: 'doc-late.pdf',
              },
            }),
          } as Response
        }

        if (url === '/api/pdf-viewer/documents/doc-late') {
          return detailResponse.promise
        }

        if (url === '/api/pdf-viewer/documents/doc-late/files') {
          return urlResponse.promise
        }

        if (url === '/api/users/me/chat-route-preference') {
          return automaticChatRoutePreferenceResponse()
        }

        return {
          ok: true,
          json: async () => ({}),
        } as Response
      })

      const { unmount } = renderChat()

      expect(await screen.findByRole('button', { name: 'Unload paper' })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Session details' }))
      expect(screen.getByText('doc-late.pdf')).toBeInTheDocument()

      unmount()

      await act(async () => {
        detailResponse.resolve({
          ok: true,
          json: async () => ({
            filename: 'doc-late.pdf',
            page_count: 7,
          }),
        } as Response)
        urlResponse.resolve({
          ok: true,
          json: async () => ({
            document_id: 'doc-late',
            files: [singleMainPdfFile({ documentId: 'doc-late', displayName: 'doc-late.pdf', pageCount: 7 })],
          }),
        } as Response)
        await Promise.resolve()
        await Promise.resolve()
      })

      expect(listener).not.toHaveBeenCalled()
      expect(localStorage.getItem(chatStorageKeys.pdfViewerSession)).toBeNull()
    } finally {
      window.removeEventListener('pdf-viewer-document-changed', listener as EventListener)
    }
  })

  // Wording approved by Chris on 23 Nov 2026: the active document is "the paper" (it can be a text file).
  it.each([
    ['a refused unload', 'refused', 'Failed to unload the paper. Please try again.'],
    ['an unload that errors', 'throws', 'An error occurred while unloading the paper.'],
  ])('says so about the paper after %s, and asks about "the active paper" when it has no name', async (_label, outcome, message) => {
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => undefined)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    try {
      vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url === '/health/deep') {
          return { ok: true, json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }) } as Response
        }
        if (url === '/api/chat/conversation') {
          return { ok: true, json: async () => ({ is_active: true }) } as Response
        }
        if (url === '/api/chat/document' && init?.method === 'DELETE') {
          if (outcome === 'throws') throw new Error('network down')
          return { ok: false, json: async () => ({}) } as Response
        }
        if (url === '/api/chat/document') {
          return { ok: true, json: async () => ({ active: true, document: { id: 'doc-a', filename: null } }) } as Response
        }
        const viewerDocumentId = url.match(/^\/api\/pdf-viewer\/documents\/([^/]+)\/files$/)?.[1]
        if (viewerDocumentId) {
          return {
            ok: true,
            json: async () => ({ document_id: viewerDocumentId, files: [singleMainPdfFile({ documentId: viewerDocumentId })] }),
          } as Response
        }
        if (url === '/api/users/me/chat-route-preference') {
          return automaticChatRoutePreferenceResponse()
        }
        return { ok: true, json: async () => ({ filename: 'made-up-paper.pdf' }) } as Response
      })

      renderChat()
      fireEvent.click(await screen.findByRole('button', { name: 'Unload paper' }))

      await waitFor(() => expect(alertSpy).toHaveBeenCalledWith(message))
      expect(confirmSpy).toHaveBeenCalledWith(
        'Are you sure you want to unload "the active paper"? You can reload it later from the Documents panel.',
      )
    } finally {
      alertSpy.mockRestore()
      confirmSpy.mockRestore()
    }
  })

  it('ignores a superseded PDF unload failure after a newer document change wins', async () => {
    const unloadResponse = createDeferredResponse()
    const viewerListener = vi.fn()
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => undefined)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    window.addEventListener('pdf-viewer-document-changed', viewerListener as EventListener)

    try {
      vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)

        if (url === '/health/deep') {
          return {
            ok: true,
            json: async () => ({
              services: {
                weaviate: 'connected',
                curation_db: 'connected',
              },
            }),
          } as Response
        }

        if (url === '/api/chat/conversation') {
          return {
            ok: true,
            json: async () => ({ is_active: true }),
          } as Response
        }

        if (url === '/api/chat/conversation/reset') {
          return {
            ok: true,
            json: async () => ({ session_id: 'session-doc-b' }),
          } as Response
        }

        if (url === '/api/chat/document' && init?.method === 'DELETE') {
          return unloadResponse.promise
        }

        if (url === '/api/chat/document') {
          return {
            ok: true,
            json: async () => ({
              active: true,
              document: { id: 'doc-a', filename: 'doc-a.pdf' },
            }),
          } as Response
        }

        const documentId = url.match(/^\/api\/pdf-viewer\/documents\/([^/]+)$/)?.[1]
        if (documentId) {
          return {
            ok: true,
            json: async () => ({ filename: `${documentId}.pdf`, page_count: 7 }),
          } as Response
        }

        const viewerDocumentId = url.match(/^\/api\/pdf-viewer\/documents\/([^/]+)\/files$/)?.[1]
        if (viewerDocumentId) {
          return {
            ok: true,
            json: async () => ({
              document_id: viewerDocumentId,
              files: [singleMainPdfFile({ documentId: viewerDocumentId, displayName: `${viewerDocumentId}.pdf`, pageCount: 7 })],
            }),
          } as Response
        }

        if (url === '/api/users/me/chat-route-preference') {
          return automaticChatRoutePreferenceResponse()
        }

        return {
          ok: true,
          json: async () => ({}),
        } as Response
      })

      renderChat()
      expect(await screen.findByRole('button', { name: 'Unload paper' })).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Unload paper' }))
      expect(await screen.findByRole('button', { name: 'Unloading...' })).toBeDisabled()

      await act(async () => {
        window.dispatchEvent(new CustomEvent('chat-document-changed', {
          detail: {
            active: true,
            document: { id: 'doc-b', filename: 'doc-b.pdf' },
          },
        }))
      })

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Unload paper' })).not.toBeDisabled()
      })

      await waitFor(() => {
        expect(localStorage.getItem(chatStorageKeys.activeDocument)).toContain('"id":"doc-b"')
        expect(localStorage.getItem(chatStorageKeys.pdfViewerSession)).toContain('"documentId":"doc-b"')
        expect(viewerListener).toHaveBeenCalledWith(expect.objectContaining({
          detail: expect.objectContaining({ documentId: 'doc-b' }),
        }))
      })

      await act(async () => {
        unloadResponse.reject(new DOMException('Superseded', 'AbortError'))
        await Promise.resolve()
      })

      expect(screen.getByRole('button', { name: 'Unload paper' })).not.toBeDisabled()
      fireEvent.click(screen.getByRole('button', { name: 'Session details' }))
      expect(screen.getByText('doc-b.pdf')).toBeInTheDocument()
      expect(alertSpy).not.toHaveBeenCalled()
      expect(localStorage.getItem(chatStorageKeys.activeDocument)).toContain('"id":"doc-b"')
      expect(localStorage.getItem(chatStorageKeys.pdfViewerSession)).toContain('"documentId":"doc-b"')
    } finally {
      window.removeEventListener('pdf-viewer-document-changed', viewerListener as EventListener)
      alertSpy.mockRestore()
      confirmSpy.mockRestore()
    }
  })

  it('does not dispatch pdf overlay updates for chunk provenance metadata', async () => {
    const listener = vi.fn()
    window.addEventListener('pdf-overlay-update', listener as EventListener)

    try {
      renderChat({
        events: [
          {
            type: 'CHUNK_PROVENANCE',
            chunk_id: 'chunk-42',
            document_id: 'doc-7',
            doc_items: [
              {
                page_no: 4,
                bbox: { left: 11, top: 22, right: 33, bottom: 5, coord_origin: 'BOTTOMLEFT' },
              },
            ],
          },
          {
            type: 'TEXT_MESSAGE_CONTENT',
            content: 'Chunk provenance was ignored for viewer overlays.',
          },
        ],
      })

      expect(
        await screen.findByText('Chunk provenance was ignored for viewer overlays.'),
      ).toBeInTheDocument()
      expect(listener).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener('pdf-overlay-update', listener as EventListener)
    }
  })

  it('copies user messages with the shared clipboard fallback helper path', async () => {
    const writeTextSpy = vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('blocked'))
    const originalExecCommand = (document as Document & { execCommand?: typeof document.execCommand }).execCommand
    const execCommandSpy = vi.fn(() => true)
    Object.assign(document, { execCommand: execCommandSpy })

    const { sendMessage } = renderChat({ sessionId: 'session-1' })

    const input = screen.getByPlaceholderText('Type your message...')
    fireEvent.change(input, { target: { value: 'Copy this user message' } })
    fireEvent.keyPress(input, { key: 'Enter', code: 'Enter', charCode: 13 })

    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith(
        'Copy this user message',
        'session-1',
        expect.objectContaining({
          turnId: expect.any(String),
        }),
      )
    })

    expect(await screen.findByText('Copy this user message')).toBeInTheDocument()

    fireEvent.click(screen.getByTitle('Copy to clipboard'))

    await waitFor(() => {
      expect(writeTextSpy).toHaveBeenCalledWith('Copy this user message')
      expect(execCommandSpy).toHaveBeenCalledWith('copy')
    })

    writeTextSpy.mockRestore()
    if (originalExecCommand) {
      Object.assign(document, { execCommand: originalExecCommand })
    } else {
      Object.assign(document, {
        execCommand: undefined as unknown as typeof document.execCommand,
      })
    }
  })

  it('opens message feedback as a modeless draft while chat remains editable', async () => {
    renderChat({
      sessionId: 'session-1',
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'The assistant response that needs curator feedback.',
          trace_id: 'trace-1',
        },
      ],
    })

    expect(
      await screen.findByText('The assistant response that needs curator feedback.')
    ).toBeInTheDocument()

    fireEvent.click(await screen.findByRole('button', { name: 'Feedback' }))

    const dialog = await screen.findByRole('dialog', { name: 'Provide Feedback' })
    expect(dialog).toHaveAttribute('aria-modal', 'false')
    await waitFor(() => {
      expect(document.querySelector('.MuiBackdrop-root')).not.toBeInTheDocument()
    })

    fireEvent.change(screen.getByPlaceholderText(/enter your detailed feedback here/i), {
      target: { value: 'I need to compare this against another turn.' },
    })
    fireEvent.change(screen.getByPlaceholderText('Type your message...'), {
      target: { value: 'Follow-up question behind the popup' },
    })

    expect(screen.getByPlaceholderText(/enter your detailed feedback here/i)).toHaveValue(
      'I need to compare this against another turn.'
    )
    expect(screen.getByPlaceholderText('Type your message...')).toHaveValue(
      'Follow-up question behind the popup'
    )
  })

  it('attaches evidence summaries to the latest assistant message', async () => {
    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Extraction complete for the highlighted entities.',
        },
        {
          type: 'evidence_summary',
          curation_supported: true,
          curation_adapter_key: 'gene',
          evidence_records: [
            {
              entity: 'crumb',
              verified_quote: 'Crumb is essential for maintaining epithelial polarity.',
              page: 4,
              section: 'Results',
              subsection: 'Gene Expression Analysis',
              chunk_id: 'chunk-1',
              figure_reference: 'Figure 2A',
            },
          ],
        },
      ],
    })

    expect(
      await screen.findByText('Extraction complete for the highlighted entities.')
    ).toBeInTheDocument()
    expect(await screen.findByText('1 evidence quotes')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'crumb 1' }))

    expect(
      await screen.findByRole('button', {
        name: 'Show this evidence in the paper: Crumb is essential for maintaining epithelial polarity.',
      })
    ).toBeInTheDocument()
  })

  it('removes duplicate inline evidence sections once evidence records are attached', async () => {
    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: [
            'The genes that are the focus of this publication are:',
            '',
            '1. **crumbs (crb)**',
            '   - Normalized ID: FB:FBgn0000368',
            '   - Evidence: Changes in molecular organization following abnormal PRC development in crumbs mutants.',
            '',
            '**Citations:**',
            '- Section: Results and Discussion, Page: 1',
            '',
            '**Sources:**',
            '- Gene Extraction Analysis',
          ].join('\n'),
        },
        {
          type: 'evidence_summary',
          evidence_records: [
            {
              entity: 'crumbs',
              verified_quote: 'Changes in molecular organization following abnormal PRC development in crumbs mutants.',
              page: 1,
              section: 'Results and Discussion',
              chunk_id: 'chunk-1',
            },
          ],
        },
      ],
    })

    expect(
      await screen.findByText(/The genes that are the focus of this publication are:/)
    ).toBeInTheDocument()
    expect(screen.queryByText(/Evidence:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Citations:/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Sources:/)).not.toBeInTheDocument()
    expect(await screen.findByText('1 evidence quotes')).toBeInTheDocument()
  })
  it('shows the evidence footer action for streamed assistant messages with an active document', async () => {
    openCurationWorkspaceMock.mockResolvedValueOnce('curation-session-evidence')
    mockChatFetch({
      activeDocument: {
        id: 'doc-7',
        filename: 'doc-7.pdf',
      },
    })

    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Extraction complete for the highlighted entities.',
        },
        {
          type: 'evidence_summary',
          curation_supported: true,
          curation_adapter_key: 'gene',
          evidence_records: [
            {
              entity: 'crumb',
              verified_quote: 'Crumb is essential for maintaining epithelial polarity.',
              page: 4,
              section: 'Results',
              subsection: 'Gene Expression Analysis',
              chunk_id: 'chunk-1',
            },
          ],
        },
      ],
    })

    fireEvent.click(await screen.findByRole('button', { name: 'crumb 1' }))

    expect(
      await screen.findByText('Full evidence review with PDF highlighting →')
    ).toBeInTheDocument()

    fireEvent.click(screen.getByText('Review & Curate'))

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          documentId: 'doc-7',
          originSessionId: 'session-1',
          adapterKeys: ['gene'],
          navigate: mockNavigate,
        })
      )
    })
  })

  it('offers Review & Curate for a reviewable result that has no evidence', async () => {
    openCurationWorkspaceMock.mockResolvedValueOnce('curation-session-negated')
    mockChatFetch({
      activeDocument: {
        id: 'doc-7',
        filename: 'doc-7.pdf',
      },
    })

    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'This paper has no data for the topic.',
        },
        {
          type: 'evidence_summary',
          curation_supported: true,
          curation_adapter_key: 'topic_entity_tag',
          evidence_records: [],
        },
      ],
    })

    expect(await screen.findByText('This paper has no data for the topic.')).toBeInTheDocument()
    expect(screen.queryByText('0 evidence quotes')).not.toBeInTheDocument()

    fireEvent.click(await screen.findByRole('button', { name: 'Review & Curate' }))

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          documentId: 'doc-7',
          originSessionId: 'session-1',
          adapterKeys: ['topic_entity_tag'],
          navigate: mockNavigate,
        })
      )
    })
  })

  it('offers nothing when a result has no evidence and is not reviewable', async () => {
    mockChatFetch({
      activeDocument: {
        id: 'doc-7',
        filename: 'doc-7.pdf',
      },
    })

    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Nothing to review here.',
        },
        {
          type: 'evidence_summary',
          curation_supported: false,
          evidence_records: [],
        },
      ],
    })

    expect(await screen.findByText('Nothing to review here.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Review & Curate' })).not.toBeInTheDocument()
  })

  it('shows the unsupported curation message for evidence-only generic extraction results', async () => {
    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'The publication mentions three transgenic fly lines central to the experiments.',
        },
        {
          type: 'evidence_summary',
          curation_supported: false,
          evidence_records: [
            {
              entity: 'crb 11A22',
              verified_quote: 'crb 11A22 and crb p13A9.',
              page: 1,
              section: 'Results and Discussion',
              chunk_id: 'chunk-unsupported-1',
            },
          ],
        },
      ],
    })

    fireEvent.click(await screen.findByRole('button', { name: 'crb 11A22 1' }))
    fireEvent.click(screen.getByText('Review & Curate'))

    expect(openCurationWorkspaceMock).not.toHaveBeenCalled()
    expect(emitGlobalToastMock).toHaveBeenCalledWith({
      message:
        "This data type is not supported for curation review yet. Review & Curate currently supports only findings from supported specialized agents in Agent Studio's PDF Extraction category.",
      severity: 'warning',
    })
  })

  it('does not show the curation DB outage warning when the service is not configured', async () => {
    mockChatFetch({ curationDbStatus: 'not_configured' })

    renderChat()

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith('/health/deep')
    })

    expect(screen.queryByText(CURATION_DB_WARNING)).not.toBeInTheDocument()
  })

  it.each(['disconnected', 'error'])(
    'shows the curation DB outage warning when /health/deep reports %s',
    async (curationDbStatus) => {
      mockChatFetch({ curationDbStatus })

      renderChat()

      await waitFor(() => {
        expect(screen.getByText(CURATION_DB_WARNING)).toBeInTheDocument()
      })
    }
  )

  it('shows the weaviate outage warning when /health/deep reports it as disconnected', async () => {
    mockChatFetch({ weaviateStatus: 'disconnected' })

    renderChat()

    await waitFor(() => {
      expect(
        screen.getByText('Weaviate database connection lost - PDF search unavailable')
      ).toBeInTheDocument()
    })
  })

  it('always shows the Prepare for Curation button', () => {
    renderChat()

    expect(
      screen.getByRole('button', { name: /prepare for curation/i })
    ).toBeInTheDocument()
  })

  it('shows the durable session ID controls in the Session details popover when a session exists', async () => {
    const user = userEvent.setup()
    renderChat({ sessionId: 'session-1' })

    expect(screen.queryByText('session-1')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    expect(screen.getByText('session-1')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Copy session ID' })).toBeInTheDocument()
  })

  it('does not render copy session ID controls when there is no session ID', async () => {
    const user = userEvent.setup()
    renderChat({ sessionId: null })

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    expect(screen.getByText('No active session')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Copy session ID' })).not.toBeInTheDocument()
  })

  it('keeps long session IDs out of the header bar and exposes the full value inside Session details', async () => {
    const user = userEvent.setup()
    const longSessionId = '31c45cf4-5dbf-48fe-811c-a9184351fe15'

    renderChat({ sessionId: longSessionId })

    expect(screen.queryByText(longSessionId)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    expect(screen.getByText(longSessionId)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Copy session ID' })).toBeInTheDocument()
  })

  it('copies the durable session ID from Session details and clears the feedback after 1.5 seconds', async () => {
    const user = userEvent.setup()
    const writeTextSpy = vi.spyOn(navigator.clipboard, 'writeText')

    renderChat({ sessionId: 'session-1' })

    await user.click(screen.getByRole('button', { name: 'Session details' }))
    const dialog = screen.getByRole('dialog', { name: 'Session details' })
    await user.click(within(dialog).getByRole('button', { name: 'Copy session ID' }))

    expect(writeTextSpy).toHaveBeenCalledWith('session-1')
    expect(within(dialog).getByRole('status')).toHaveTextContent('Copied!')

    await waitFor(() => {
      expect(within(dialog).getByRole('status')).not.toHaveTextContent('Copied!')
    }, { timeout: 2500 })
  })

  it('loads prep scope, confirms prep, and triggers the curation prep API', async () => {
    mockChatFetch({
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 4 candidate annotations. Prepare all for curation review?',
        candidate_count: 4,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 4,
        extraction_result_count: 2,
        conversation_message_count: 6,
        adapter_keys: ['disease'],
        discussed_adapter_keys: ['disease'],
        blocking_reasons: [],
      },
      prepRun: {
        summary_text: 'Prepared 2 candidate annotations for curation review.',
        document_id: 'doc-disease-1',
        candidate_count: 2,
        warnings: ['Review warnings are available.'],
        processing_notes: ['Prep completed successfully.'],
        adapter_keys: ['disease'],
        prepared_sessions: [
          {
            session_id: 'curation-session-disease',
            adapter_key: 'disease',
            created: true,
          },
        ],
      },
    })

    renderChat()

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))

    expect(
      await screen.findByText('You discussed 4 candidate annotations. Prepare all for curation review?')
    ).toBeInTheDocument()

    expect(global.fetch).toHaveBeenCalledWith(
      '/api/curation-workspace/prep/preview?session_id=session-1',
      {
        credentials: 'include',
      }
    )

    fireEvent.click(screen.getByRole('button', { name: /start prep/i }))

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith('/api/curation-workspace/prep', {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          session_id: 'session-1',
          adapter_keys: ['disease'],
        }),
      })
    })

    expect(
      await screen.findByText(/Prepared 2 candidate annotations for curation review\./i)
    ).toBeInTheDocument()
  })

  it('shows the approved Card 19 message when POST /prep returns 409 result_quotes_removed_file', async () => {
    mockChatFetch({
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 2 candidate annotations. Prepare all for curation review?',
        candidate_count: 2,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 2,
        extraction_result_count: 1,
        conversation_message_count: 4,
        adapter_keys: ['disease'],
        discussed_adapter_keys: ['disease'],
        blocking_reasons: [],
      },
      prepRunResponse: new Response(
        JSON.stringify({
          detail: { error: 'result_quotes_removed_file' },
        }),
        {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    })

    renderChat({ sessionId: 'session-1' })

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))
    fireEvent.click(await screen.findByRole('button', { name: /start prep/i }))

    const expectedMessage =
      "This paper's newest result quotes a file that was removed from the paper. Run the extraction again to review it."
    expect((await screen.findAllByText(expectedMessage)).length).toBeGreaterThanOrEqual(1)
    expect(screen.queryByText(/result_quotes_removed_file/)).not.toBeInTheDocument()
  })

  it('prepares all adapters in scope and opens the first prepared session', async () => {
    openCurationWorkspaceMock.mockResolvedValueOnce('curation-session-gene')
    mockChatFetch({
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 4 candidate annotations across gene and disease adapters. Prepare all for curation review?',
        candidate_count: 4,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 4,
        extraction_result_count: 2,
        conversation_message_count: 6,
        adapter_keys: ['gene', 'disease'],
        discussed_adapter_keys: ['gene', 'disease'],
        blocking_reasons: [],
      },
      prepRun: {
        summary_text: 'Prepared 4 candidate annotations for curation review across gene and disease adapters.',
        document_id: 'doc-1',
        candidate_count: 4,
        warnings: [],
        processing_notes: [],
        adapter_keys: ['gene', 'disease'],
        prepared_sessions: [
          {
            session_id: 'curation-session-gene',
            adapter_key: 'gene',
            created: true,
          },
          {
            session_id: 'curation-session-disease',
            adapter_key: 'disease',
            created: true,
          },
        ],
      },
    })

    renderChat({
      sessionId: 'session-1',
    })

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))
    fireEvent.click(await screen.findByRole('button', { name: /start prep/i }))

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith('/api/curation-workspace/prep', {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          session_id: 'session-1',
          adapter_keys: ['gene', 'disease'],
        }),
      })
    })

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          sessionId: 'curation-session-gene',
          documentId: 'doc-1',
          originSessionId: 'session-1',
          adapterKeys: ['gene'],
          navigate: mockNavigate,
        }),
      )
    })

    expect(
      await screen.findByText(
        /Additional prepared sessions are available in Curation Inventory\./i,
      ),
    ).toBeInTheDocument()
    expect(emitGlobalToastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        severity: 'info',
      }),
    )
  })

  it('warns when prep can continue but the chat also contains unsupported evidence-only findings', async () => {
    mockChatFetch({
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 4 candidate annotations. Prepare all for curation review?',
        candidate_count: 4,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 4,
        extraction_result_count: 2,
        conversation_message_count: 6,
        adapter_keys: ['disease'],
        discussed_adapter_keys: ['disease'],
        blocking_reasons: [],
      },
    })

    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Supported findings are ready.',
        },
        {
          type: 'evidence_summary',
          curation_supported: true,
          curation_adapter_key: 'disease',
          evidence_records: [
            {
              entity: 'disease example',
              verified_quote: 'Supported disease evidence.',
              page: 2,
              section: 'Results',
              chunk_id: 'chunk-supported-1',
            },
          ],
        },
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Generic PDF extraction also found unsupported data.',
        },
        {
          type: 'evidence_summary',
          curation_supported: false,
          evidence_records: [
            {
              entity: 'transgenic line',
              verified_quote: 'Unsupported transgenic line evidence.',
              page: 3,
              section: 'Methods',
              chunk_id: 'chunk-unsupported-2',
            },
          ],
        },
      ],
    })

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))

    expect(
      await screen.findByText(
        "This chat also contains data types that are not supported for curation review yet. Prepare for Curation will include only findings from supported specialized agents in Agent Studio's PDF Extraction category.",
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText('You discussed 4 candidate annotations. Prepare all for curation review?'),
    ).toBeInTheDocument()
  })

  it('replaces the empty prep message when the chat only contains unsupported evidence-only findings', async () => {
    mockChatFetch({
      prepPreview: {
        ready: false,
        summary_text: 'No candidate annotations are available from this chat yet.',
        candidate_count: 0,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 0,
        extraction_result_count: 0,
        conversation_message_count: 0,
        adapter_keys: [],
        discussed_adapter_keys: [],
        blocking_reasons: ['No candidate annotations are available from this chat yet.'],
      },
    })

    renderChat({
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Generic PDF extraction found unsupported content.',
        },
        {
          type: 'evidence_summary',
          curation_supported: false,
          evidence_records: [
            {
              entity: 'transgenic line',
              verified_quote: 'Unsupported transgenic line evidence.',
              page: 3,
              section: 'Methods',
              chunk_id: 'chunk-unsupported-3',
            },
          ],
        },
      ],
    })

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))

    expect(
      await screen.findByText(
        "This data type is not supported for curation review yet. Review & Curate currently supports only findings from supported specialized agents in Agent Studio's PDF Extraction category.",
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText('Extraction runs')
    ).toBeInTheDocument()
  })

  it('shows evidence-backed prep availability instead of contradictory discussed counts', async () => {
    mockChatFetch({
      prepPreview: {
        ready: false,
        summary_text: 'No evidence-verified candidates were available to prepare for curation review.',
        candidate_count: 5,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 0,
        extraction_result_count: 2,
        conversation_message_count: 0,
        adapter_keys: [],
        discussed_adapter_keys: ['gene', 'allele'],
        blocking_reasons: ['No evidence-verified candidates were available to prepare for curation review.'],
      },
    })

    renderChat()

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))

    expect(
      await screen.findByText('No evidence-verified candidates were available to prepare for curation review.'),
    ).toBeInTheDocument()
    expect(screen.getByText('Ready candidates')).toBeInTheDocument()
    expect(screen.getByText('Discussed')).toBeInTheDocument()
    expect(screen.getByText('5')).toBeInTheDocument()
    expect(screen.getAllByText('0').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByRole('button', { name: /start prep/i })).toBeDisabled()
  })

  it('opens the curation workspace after prep completes for an active document', async () => {
    openCurationWorkspaceMock
      .mockResolvedValueOnce('curation-session-1')
      .mockResolvedValueOnce('curation-session-1')
    mockChatFetch({
      activeDocument: {
        id: 'doc-1',
        filename: 'doc-1.pdf',
      },
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 2 candidate annotations. Prepare all for curation review?',
        candidate_count: 2,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 2,
        extraction_result_count: 1,
        conversation_message_count: 4,
        adapter_keys: ['gene'],
        discussed_adapter_keys: ['gene'],
        blocking_reasons: [],
      },
      prepRun: {
        summary_text: 'Prepared 2 candidate annotations for curation review.',
        document_id: 'doc-1',
        candidate_count: 2,
        warnings: [],
        processing_notes: [],
        adapter_keys: ['gene'],
        prepared_sessions: [
          {
            session_id: 'curation-session-1',
            adapter_key: 'gene',
            created: true,
          },
        ],
      },
    })

    renderChat()

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))
    fireEvent.click(await screen.findByRole('button', { name: /start prep/i }))

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          sessionId: 'curation-session-1',
          documentId: 'doc-1',
          originSessionId: 'session-1',
          adapterKeys: ['gene'],
          navigate: mockNavigate,
        })
      )
    })

    expect(
      await screen.findByText(/Prepared 2 candidate annotations for curation review\./i)
    ).toBeInTheDocument()

    openCurationWorkspaceMock.mockClear()

    fireEvent.click(await screen.findByRole('button', { name: /review & curate/i }))

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          sessionId: 'curation-session-1',
          documentId: 'doc-1',
          originSessionId: 'session-1',
          adapterKeys: ['gene'],
          navigate: mockNavigate,
        })
      )
    })
  })

  it('opens the curation workspace after prep completes even when active document state is missing', async () => {
    openCurationWorkspaceMock.mockResolvedValueOnce('curation-session-from-backend')
    mockChatFetch({
      prepPreview: {
        ready: true,
        summary_text: 'You discussed 1 candidate annotation. Prepare all for curation review?',
        candidate_count: 1,
        unscoped_candidate_count: 0,
        preparable_candidate_count: 1,
        extraction_result_count: 1,
        conversation_message_count: 2,
        adapter_keys: ['gene'],
        discussed_adapter_keys: ['gene'],
        blocking_reasons: [],
      },
      prepRun: {
        summary_text: 'Prepared 1 candidate annotation for curation review.',
        document_id: 'doc-from-backend',
        candidate_count: 1,
        warnings: [],
        processing_notes: [],
        adapter_keys: ['gene'],
        prepared_sessions: [
          {
            session_id: 'curation-session-from-backend',
            adapter_key: 'gene',
            created: true,
          },
        ],
      },
    })

    renderChat()

    fireEvent.click(screen.getByRole('button', { name: /prepare for curation/i }))
    fireEvent.click(await screen.findByRole('button', { name: /start prep/i }))

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          sessionId: 'curation-session-from-backend',
          documentId: 'doc-from-backend',
          originSessionId: 'session-1',
          adapterKeys: ['gene'],
          navigate: mockNavigate,
        })
      )
    })
  })
})

describe('Chat turn reconciliation', () => {
  beforeEach(() => {
    mockAuthState.user = { uid: 'user-1', email: 'curator@example.org' }
    localStorage.clear()
    Element.prototype.scrollIntoView = vi.fn()
    mockNavigate.mockReset()
    openCurationWorkspaceMock.mockReset()
    emitGlobalToastMock.mockReset()
    mockChatFetch()
  })

  it('shows a partial flow outcome rather than hiding the finished progress notice', async () => {
    renderChat({ events: [
      { type: 'FLOW_STARTED', session_id: 'session-1', timestamp: '2026-10-13T20:00:00Z', flow_name: 'Expression flow', total_steps: 3 },
      { type: 'FLOW_STEP_STARTED', session_id: 'session-1', step: 3, step_name: 'Format results' },
      { type: 'FLOW_FINISHED', session_id: 'session-1', status: 'completed', output_status: 'partial' },
    ] })
    expect(await screen.findByText('"Expression flow" produced a partial result')).toBeInTheDocument()
    expect(screen.getByTestId('flow-run-progress')).toHaveAttribute('data-status', 'partial')
  })

  it('shows the latest activity immediately without replaying a burst of old statuses', async () => {
    renderChat({
      isLoading: true,
      events: [
        { type: 'PROGRESS', message: 'Searching the paper…' },
        { type: 'PROGRESS', message: 'Validating alleles…' },
        { type: 'PROGRESS', message: 'Preparing your CSV…' },
      ],
    })

    expect(await screen.findByRole('status')).toHaveTextContent('Preparing your CSV…')
    expect(screen.queryByText('Searching the paper…')).not.toBeInTheDocument()
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
  })

  it('shows flow step progress beside the activity line while a flow runs', async () => {
    renderChat({
      isLoading: true,
      events: [
        {
          type: 'FLOW_STARTED',
          session_id: 'session-1',
          timestamp: new Date().toISOString(),
          flow_name: 'Expression flow',
          total_steps: 3,
        },
        {
          type: 'FLOW_STEP_STARTED',
          session_id: 'session-1',
          timestamp: new Date().toISOString(),
          step: 2,
          total_steps: 3,
          step_name: 'Find expression',
        },
        { type: 'PROGRESS', message: 'Searching the paper…' },
      ],
    })

    expect(await screen.findByText('Step 2 of 3: Find expression')).toBeInTheDocument()
    expect(screen.getByRole('progressbar', { name: 'Flow progress' })).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('Searching the paper…')
  })

  it('removes flow progress once the flow completes', async () => {
    renderChat({
      isLoading: false,
      events: [
        {
          type: 'FLOW_STARTED',
          session_id: 'session-1',
          timestamp: new Date().toISOString(),
          flow_name: 'Expression flow',
          total_steps: 1,
        },
        {
          type: 'FLOW_STEP_STARTED',
          session_id: 'session-1',
          timestamp: new Date().toISOString(),
          step: 1,
          total_steps: 1,
          step_name: 'Find expression',
        },
        { type: 'FLOW_FINISHED', session_id: 'session-1', status: 'completed' },
      ],
    })

    await waitFor(() => {
      expect(screen.queryByTestId('flow-run-progress')).not.toBeInTheDocument()
    })
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
  })

  it('keeps the step a failed flow stopped on next to the failure', async () => {
    renderChat({
      isLoading: false,
      events: [
        {
          type: 'FLOW_STARTED',
          session_id: 'session-1',
          turn_id: 'turn-flow-failed',
          timestamp: new Date().toISOString(),
          flow_name: 'Expression flow',
          total_steps: 3,
        },
        {
          type: 'FLOW_STEP_STARTED',
          session_id: 'session-1',
          turn_id: 'turn-flow-failed',
          timestamp: new Date().toISOString(),
          step: 2,
          total_steps: 3,
          step_name: 'Find expression',
        },
        {
          type: 'RUN_ERROR',
          session_id: 'session-1',
          turn_id: 'turn-flow-failed',
          message: 'Flow execution failed unexpectedly.',
        },
      ],
    })

    expect(await screen.findByText('Stopped at step 2 of 3: Find expression')).toBeInTheDocument()
    expect(screen.getByText('"Expression flow" did not finish')).toBeInTheDocument()
    expect(screen.getAllByText('Flow execution failed unexpectedly.').length).toBeGreaterThan(0)
  })

  it('keeps warnings and requests for input visible after activity advances', async () => {
    renderChat({
      isLoading: true,
      events: [
        { type: 'DOMAIN_WARNING', details: { message: 'Some identifiers could not be validated.' } },
        { type: 'PENDING_USER_INPUT', details: { message: 'Please choose an organism.' } },
        { type: 'PROGRESS', message: 'Preparing your response…' },
      ],
    })

    expect(await screen.findByRole('status')).toHaveTextContent('Preparing your response…')
    expect(screen.getByText('Some identifiers could not be validated.')).toBeInTheDocument()
    expect(screen.getByText('Please choose an organism.')).toBeInTheDocument()
  })

  it('shows terminal failure notices on the assistant turn matched by turn_id', async () => {
    renderChat({
      sessionId: 'session-1',
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-failure-1',
          trace_id: 'trace-failure-1',
          content: 'Partial assistant reply',
        },
        {
          type: 'turn_failed',
          session_id: 'session-1',
          turn_id: 'turn-failure-1',
          trace_id: 'trace-failure-1',
          message: 'Chat completed, but durable side effects could not be saved.',
        },
      ],
    })

    expect(await screen.findByText('Partial assistant reply')).toBeInTheDocument()
    expect(
      await screen.findByText('Chat completed, but durable side effects could not be saved.'),
    ).toBeInTheDocument()
  })

  it('keeps terminal failure notices readable inside assistant bubbles in light mode', async () => {
    const theme = createAppTheme('light')
    renderChat(
      {
        sessionId: 'session-1',
        events: [
          {
            type: 'TEXT_MESSAGE_CONTENT',
            session_id: 'session-1',
            turn_id: 'turn-failure-contrast',
            trace_id: 'trace-failure-contrast',
            content: 'Partial assistant reply',
          },
          {
            type: 'turn_failed',
            session_id: 'session-1',
            turn_id: 'turn-failure-contrast',
            trace_id: 'trace-failure-contrast',
            message: 'Chat completed, but durable side effects could not be saved.',
          },
        ],
      },
      { themeMode: 'light' },
    )

    const notice = await screen.findByRole('alert')

    expect(notice).toHaveTextContent('Chat completed, but durable side effects could not be saved.')
    expect(notice).toHaveStyle({
      background: 'rgba(0, 0, 0, 0.18)',
      color: theme.palette.secondary.contrastText,
    })
  })

  it.each<ThemeMode>(['light', 'dark'])(
    'keeps limit notices readable in %s mode',
    async (themeMode) => {
      const theme = createAppTheme(themeMode)
      const expectedColor = themeMode === 'dark'
        ? theme.palette.info.light
        : theme.palette.info.dark

      renderChat(
        {
          sessionId: 'session-1',
          events: [
            {
              type: 'DOMAIN_WARNING',
              details: {
                applied_limit: 50,
                warnings: ['Filtered to mouse records.'],
              },
            },
          ],
        },
        { themeMode },
      )

      const noticeText = await screen.findByText(
        'Applied limit: 50 | Warnings: Filtered to mouse records.'
      )

      expect(noticeText.parentElement!).toHaveStyle({
        color: expectedColor,
      })
    }
  )

  it('maps RUN_ERROR to assistant failure state for the matching turn', async () => {
    renderChat({
      sessionId: 'session-1',
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-run-error-1',
          trace_id: 'trace-run-error-1',
          content: 'Starting risky flow',
        },
        {
          type: 'RUN_ERROR',
          session_id: 'session-1',
          turn_id: 'turn-run-error-1',
          trace_id: 'trace-run-error-1',
          message: 'The flow runner reported a timeout.',
        },
      ],
    })

    expect(await screen.findByText('Starting risky flow')).toBeInTheDocument()
    expect(
      await screen.findByText('The flow runner reported a timeout.'),
    ).toBeInTheDocument()
  })

  it('shows a terminal required PDF read error while retaining partial work', async () => {
    const message = "There was an error reading the PDF. We couldn't continue the extraction."
    renderChat({ sessionId: 'session-1', events: [
      { type: 'TEXT_MESSAGE_CONTENT', session_id: 'session-1', turn_id: 'pdf-failed', content: 'Partial evidence inspection' },
      { type: 'RUN_ERROR', session_id: 'session-1', turn_id: 'pdf-failed', message,
        failure_category: 'pdf_read_failed', retryable: false },
    ] })
    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.getByText('Partial evidence inspection')).toBeInTheDocument()
    expect(vi.mocked(global.fetch).mock.calls.some(([url]) => String(url).includes('/assistant-rescue'))).toBe(false)
  })

  it('does not rescue an unfinished request as a completed response when saving its failure notice fails', async () => {
    renderChat({ sessionId: 'session-1', events: [
      { type: 'TEXT_MESSAGE_CONTENT', session_id: 'session-1', turn_id: 'failed-save', content: 'Partial work' },
      { type: 'turn_save_failed', session_id: 'session-1', turn_id: 'failed-save',
        message: 'Provider busy. This notice could not be saved.', assistant_rescue_allowed: false },
    ] })
    expect(await screen.findByText('Provider busy. This notice could not be saved.')).toBeInTheDocument()
    expect(screen.getByText('Partial work')).toBeInTheDocument()
    expect(vi.mocked(global.fetch).mock.calls.some(([url]) => String(url).includes('/assistant-rescue'))).toBe(false)
  })

  it('rescues turn_save_failed output exactly once per turn and preserves the streamed content', async () => {
    const rescueBodies: Array<Record<string, unknown>> = []

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)

      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({
            services: {
              weaviate: 'connected',
              curation_db: 'connected',
            },
          }),
        } as Response
      }

      if (url === '/api/chat/document') {
        return {
          ok: true,
          json: async () => ({
            active: false,
            document: null,
          }),
        } as Response
      }

      if (url === '/api/chat/conversation') {
        return {
          ok: true,
          json: async () => ({
            is_active: true,
          }),
        } as Response
      }

      if (url === '/api/chat/session-1/assistant-rescue' && init?.method === 'POST') {
        rescueBodies.push(JSON.parse(String(init.body)) as Record<string, unknown>)
        return {
          ok: true,
          json: async () => ({
            session_id: 'session-1',
            turn_id: 'turn-save-failed-1',
            created: true,
            trace_id: 'trace-rescue-1',
          }),
        } as Response
      }

      if (url === '/api/users/me/chat-route-preference') {
        return automaticChatRoutePreferenceResponse()
      }

      return {
        ok: true,
        json: async () => ({}),
      } as Response
    })

    renderChat({
      sessionId: 'session-1',
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-1',
          trace_id: 'trace-stream-1',
          content: 'Buffered assistant reply',
        },
        {
          type: 'turn_save_failed',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-1',
          trace_id: 'trace-stream-1',
          message: 'Chat completed, but the assistant response could not be saved.',
        },
        {
          type: 'turn_save_failed',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-1',
          trace_id: 'trace-stream-1',
          message: 'Chat completed, but the assistant response could not be saved.',
        },
      ],
    })

    expect(await screen.findByText('Buffered assistant reply')).toBeInTheDocument()

    await waitFor(() => {
      expect(rescueBodies).toHaveLength(1)
    })

    expect(rescueBodies[0]).toMatchObject({
      turn_id: 'turn-save-failed-1',
      content: 'Buffered assistant reply',
      trace_id: 'trace-stream-1',
    })

    await waitFor(() => {
      expect(screen.queryByText('Saving this response to chat history...')).not.toBeInTheDocument()
    })
  })

  it('shows a durable save error when assistant rescue fails', async () => {
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)

      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({
            services: {
              weaviate: 'connected',
              curation_db: 'connected',
            },
          }),
        } as Response
      }

      if (url === '/api/chat/document') {
        return {
          ok: true,
          json: async () => ({
            active: false,
            document: null,
          }),
        } as Response
      }

      if (url === '/api/chat/conversation') {
        return {
          ok: true,
          json: async () => ({
            is_active: true,
          }),
        } as Response
      }

      if (url === '/api/chat/session-1/assistant-rescue' && init?.method === 'POST') {
        return {
          ok: false,
          json: async () => ({
            detail: 'database unavailable',
          }),
        } as Response
      }

      if (url === '/api/users/me/chat-route-preference') {
        return automaticChatRoutePreferenceResponse()
      }

      return {
        ok: true,
        json: async () => ({}),
      } as Response
    })

    renderChat({
      sessionId: 'session-1',
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-2',
          trace_id: 'trace-stream-2',
          content: 'Rescue me',
        },
        {
          type: 'turn_save_failed',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-2',
          trace_id: 'trace-stream-2',
          message: 'Chat completed, but the assistant response could not be saved.',
        },
      ],
    })

    expect(await screen.findByText('Rescue me')).toBeInTheDocument()
    expect(
      await screen.findByText(
        'This response is shown above, but it could not be saved to chat history: database unavailable',
      ),
    ).toBeInTheDocument()
  })

  it('does not restore rescued assistant output after reset hands off to a new session', async () => {
    let resolveRescue: ((response: Response) => void) | null = null
    const onSessionChange = vi.fn()
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)

      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({
            services: {
              weaviate: 'connected',
              curation_db: 'connected',
            },
          }),
        } as Response
      }

      if (url === '/api/chat/document') {
        return {
          ok: true,
          json: async () => ({
            active: false,
            document: null,
          }),
        } as Response
      }

      if (url === '/api/chat/conversation') {
        return {
          ok: true,
          json: async () => ({
            is_active: true,
          }),
        } as Response
      }

      if (url === '/api/chat/conversation/reset' && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            session_id: 'session-2',
          }),
        } as Response
      }

      if (url === '/api/chat/session-1/assistant-rescue' && init?.method === 'POST') {
        return await new Promise<Response>((resolve) => {
          resolveRescue = resolve
        })
      }

      if (url === '/api/users/me/chat-route-preference') {
        return automaticChatRoutePreferenceResponse()
      }

      return {
        ok: true,
        json: async () => ({}),
      } as Response
    })

    const user = userEvent.setup()

    renderChat({
      sessionId: 'session-1',
      onSessionChange,
      events: [
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-3',
          trace_id: 'trace-stream-3',
          content: 'Do not restore this after reset',
        },
        {
          type: 'turn_save_failed',
          session_id: 'session-1',
          turn_id: 'turn-save-failed-3',
          trace_id: 'trace-stream-3',
          message: 'Chat completed, but the assistant response could not be saved.',
        },
      ],
    })

    expect(await screen.findByText('Do not restore this after reset')).toBeInTheDocument()

    await waitFor(() => {
      expect(resolveRescue).not.toBeNull()
    })

    await user.click(screen.getByRole('button', { name: 'Reset Chat' }))

    await waitFor(() => {
      expect(onSessionChange).toHaveBeenCalledWith('session-2')
    })

    await waitFor(() => {
      expect(screen.queryByText('Do not restore this after reset')).not.toBeInTheDocument()
    })

    await act(async () => {
      resolveRescue?.({
        ok: true,
        json: async () => ({
          session_id: 'session-1',
          turn_id: 'turn-save-failed-3',
          created: true,
          trace_id: 'trace-rescue-3',
        }),
      } as Response)
      await Promise.resolve()
    })

    expect(screen.queryByText('Do not restore this after reset')).not.toBeInTheDocument()
    expect(screen.queryByText('Saving this response to chat history...')).not.toBeInTheDocument()

    confirmSpy.mockRestore()
  })

  it('hands reset chat off through onSessionChange and clears auth-scoped audit caches', async () => {
    const oldAuditCacheKey = getChatRenderCacheKeys('user-1', 'session-1').auditEvents
    const newAuditCacheKey = getChatRenderCacheKeys('user-1', 'session-2').auditEvents
    const onSessionChange = vi.fn()
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    localStorage.setItem(oldAuditCacheKey, '[{"type":"SUPERVISOR_START"}]')
    localStorage.setItem(newAuditCacheKey, '[{"type":"SUPERVISOR_COMPLETE"}]')
    localStorage.setItem(chatStorageKeys.sessionId, 'session-1')
    localStorage.setItem(
      chatStorageKeys.messages,
      JSON.stringify({
        session_id: 'session-1',
        messages: [
          {
            role: 'user',
            content: 'Reset me',
            timestamp: new Date().toISOString(),
          },
        ],
      }),
    )

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)

      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({
            services: {
              weaviate: 'connected',
              curation_db: 'connected',
            },
          }),
        } as Response
      }

      if (url === '/api/chat/document') {
        return {
          ok: true,
          json: async () => ({
            active: false,
            document: null,
          }),
        } as Response
      }

      if (url === '/api/chat/conversation/reset' && init?.method === 'POST') {
        return {
          ok: true,
          json: async () => ({
            session_id: 'session-2',
          }),
        } as Response
      }

      if (url === '/api/chat/conversation') {
        return {
          ok: true,
          json: async () => ({
            is_active: false,
          }),
        } as Response
      }

      if (url === '/api/users/me/chat-route-preference') {
        return automaticChatRoutePreferenceResponse()
      }

      return {
        ok: true,
        json: async () => ({}),
      } as Response
    })

    renderChat({
      sessionId: 'session-1',
      onSessionChange,
    })

    expect(await screen.findByText('Reset me')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /reset chat/i }))

    await waitFor(() => {
      expect(onSessionChange).toHaveBeenCalledWith('session-2')
    })

    expect(localStorage.getItem(oldAuditCacheKey)).toBeNull()
    expect(localStorage.getItem(newAuditCacheKey)).toBeNull()
    expect(screen.queryByText('Reset me')).not.toBeInTheDocument()

    confirmSpy.mockRestore()
  })
})

describe('Chat flow evidence rendering', () => {
  beforeEach(() => {
    localStorage.clear()
    Element.prototype.scrollIntoView = vi.fn()
    mockNavigate.mockReset()
    openCurationWorkspaceMock.mockReset()
    emitGlobalToastMock.mockReset()
    mockChatFetch()
  })

  it('renders FLOW_STEP_EVIDENCE independently from assistant text events', async () => {
    const user = userEvent.setup()

    renderChat({
      sessionId: 'session-flow-evidence',
      events: [
        {
          type: 'FLOW_STEP_EVIDENCE',
          timestamp: '2026-02-26T00:00:01.000Z',
          session_id: 'session-flow-evidence',
          details: {
            flow_id: 'flow-1',
            flow_name: 'Flow Evidence',
            flow_run_id: 'run-1',
            step: 2,
            tool_name: 'ask_gene_specialist',
            agent_id: 'gene',
            agent_name: 'Gene Agent',
            evidence_records: [
              {
                entity: 'TP53',
                verified_quote: 'TP53 increased in the treated samples.',
                page: 2,
                section: 'Results',
                chunk_id: 'chunk-1',
              },
            ],
            evidence_count: 1,
            total_evidence_records: 3,
          },
        },
        {
          type: 'TEXT_MESSAGE_CONTENT',
          content: 'Found TP53 support.',
        },
      ],
    })

    await waitFor(() => {
      expect(screen.getByTestId('flow-step-evidence-card')).toBeInTheDocument()
    })

    expect(screen.getByText('Step 2 / Gene Agent / ask_gene_specialist')).toBeInTheDocument()
    expect(screen.getByText('1 evidence quote captured in this step.')).toBeInTheDocument()
    expect(screen.getByText('3 evidence quotes collected so far in this run.')).toBeInTheDocument()
    expect(screen.getByText('Found TP53 support.')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'TP53 1' }))

    expect(
      screen.getByRole('button', {
        name: 'Show this evidence in the paper: TP53 increased in the treated samples.',
      }),
    ).toBeInTheDocument()
  })

  it('labels FLOW_STEP_EVIDENCE preview totals when the record list is capped', async () => {
    const user = userEvent.setup()

    renderChat({
      sessionId: 'session-flow-evidence-preview',
      events: [
        {
          type: 'FLOW_STEP_EVIDENCE',
          timestamp: '2026-02-26T00:00:01.000Z',
          session_id: 'session-flow-evidence-preview',
          details: {
            flow_id: 'flow-1',
            flow_name: 'Flow Evidence',
            flow_run_id: 'run-1',
            step: 2,
            tool_name: 'ask_gene_specialist',
            agent_id: 'gene',
            agent_name: 'Gene Agent',
            evidence_records: [
              {
                entity: 'TP53',
                verified_quote: 'TP53 increased in the treated samples.',
                page: 2,
                section: 'Results',
                chunk_id: 'chunk-1',
              },
            ],
            evidence_count: 3,
            total_evidence_records: 7,
          },
        },
      ],
    })

    await waitFor(() => {
      expect(screen.getByTestId('flow-step-evidence-card')).toBeInTheDocument()
    })

    expect(screen.getByText('Step 2 / Gene Agent / ask_gene_specialist')).toBeInTheDocument()
    expect(
      screen.getByText('Showing 1 evidence quote preview from 3 evidence quotes captured in this step.')
    ).toBeInTheDocument()
    expect(screen.getByText('7 evidence quotes collected so far in this run.')).toBeInTheDocument()
    expect(screen.getByText('1 evidence quote preview')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'TP53 1' }))

    expect(
      screen.getByRole('button', {
        name: 'Show this evidence in the paper: TP53 increased in the treated samples.',
      }),
    ).toBeInTheDocument()
  })

  it('ignores malformed FLOW_STEP_EVIDENCE events that omit required evidence counts', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})

    try {
      renderChat({
        sessionId: 'session-flow-evidence',
        events: [
          {
            type: 'FLOW_STEP_EVIDENCE',
            timestamp: '2026-02-26T00:00:01.000Z',
            session_id: 'session-flow-evidence',
            details: {
              flow_id: 'flow-1',
              flow_name: 'Flow Evidence',
              flow_run_id: 'run-1',
              step: 2,
              tool_name: 'ask_gene_specialist',
              agent_id: 'gene',
              agent_name: 'Gene Agent',
              evidence_records: [],
              total_evidence_records: 3,
            },
          },
        ],
      })

      await waitFor(() => {
        expect(warnSpy).toHaveBeenCalledWith(
          '[Chat] Ignoring malformed FLOW_STEP_EVIDENCE event payload',
          expect.objectContaining({ type: 'FLOW_STEP_EVIDENCE' }),
        )
      })

      expect(screen.queryByTestId('flow-step-evidence-card')).not.toBeInTheDocument()
    } finally {
      warnSpy.mockRestore()
    }
  })

  it('ignores FLOW_STEP_EVIDENCE events without a valid timestamp', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})

    try {
      renderChat({
        sessionId: 'session-flow-evidence',
        events: [
          {
            type: 'FLOW_STEP_EVIDENCE',
            session_id: 'session-flow-evidence',
            details: {
              flow_id: 'flow-1',
              flow_name: 'Flow Evidence',
              flow_run_id: 'run-1',
              step: 2,
              tool_name: 'ask_gene_specialist',
              agent_id: 'gene',
              agent_name: 'Gene Agent',
              evidence_records: [],
              evidence_count: 0,
              total_evidence_records: 3,
            },
          },
        ],
      })

      await waitFor(() => {
        expect(warnSpy).toHaveBeenCalledWith(
          '[Chat] Ignoring FLOW_STEP_EVIDENCE event without a valid timestamp',
          expect.objectContaining({ type: 'FLOW_STEP_EVIDENCE' }),
        )
      })

      expect(screen.queryByTestId('flow-step-evidence-card')).not.toBeInTheDocument()
    } finally {
      warnSpy.mockRestore()
    }
  })
})

describe('Chat local container auto-scroll', () => {
  beforeEach(() => {
    mockAuthState.user = { uid: 'user-1', email: 'curator@example.org' }
    localStorage.clear()
    Element.prototype.scrollIntoView = vi.fn()
    mockNavigate.mockReset()
    openCurationWorkspaceMock.mockReset()
    emitGlobalToastMock.mockReset()
    mockChatFetch()
  })

  it('scrolls only its own messages container smoothly without calling scrollIntoView', async () => {
    const scrollIntoViewMock = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoViewMock
    const baseProps = {
      sessionId: 'session-scroll-1',
      eventStreamVersion: 0,
      processedEventCount: 0,
      isLoading: false,
      sendMessage: vi.fn().mockResolvedValue(undefined),
      markEventsProcessed: vi.fn(),
      onSessionChange: vi.fn(),
    }

    const { rerender } = renderChat({ ...baseProps, events: [] })
    const container = screen.getByTestId('messages-container')
    const scrollToMock = vi.fn()
    Object.defineProperty(container, 'scrollHeight', { configurable: true, value: 540 })
    container.scrollTo = scrollToMock

    rerender(
      <MemoryRouter>
        <Chat
          {...baseProps}
          events={[
            {
              type: 'TEXT_MESSAGE_CONTENT',
              session_id: 'session-scroll-1',
              turn_id: 'turn-scroll-1',
              delta: 'Scoped auto-scroll response',
            },
          ]}
        />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(scrollToMock).toHaveBeenCalledWith({ top: 540, behavior: 'smooth' })
    })
    expect(scrollIntoViewMock).not.toHaveBeenCalled()
  })

  it('falls back to assigning scrollTop on messages-container when scrollTo is unavailable', async () => {
    const scrollIntoViewMock = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoViewMock
    const baseProps = {
      sessionId: 'session-scroll-2',
      eventStreamVersion: 0,
      processedEventCount: 0,
      isLoading: false,
      sendMessage: vi.fn().mockResolvedValue(undefined),
      markEventsProcessed: vi.fn(),
      onSessionChange: vi.fn(),
    }

    const { rerender } = renderChat({ ...baseProps, events: [] })
    const container = screen.getByTestId('messages-container')
    Object.defineProperty(container, 'scrollHeight', { configurable: true, value: 710 })
    Object.defineProperty(container, 'scrollTo', { configurable: true, value: undefined })

    rerender(
      <MemoryRouter>
        <Chat
          {...baseProps}
          events={[
            {
              type: 'TEXT_MESSAGE_CONTENT',
              session_id: 'session-scroll-2',
              turn_id: 'turn-scroll-2',
              delta: 'Fallback scrollTop response',
            },
          ]}
        />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(container.scrollTop).toBe(710)
    })
    expect(scrollIntoViewMock).not.toHaveBeenCalled()
  })

  it('surfaces CURATION_HANDOFF_READY for a single session and preserves it across remount', async () => {
    const view = renderChat({
      sessionId: 'session-handoff-1',
      events: [
        {
          type: 'CURATION_HANDOFF_READY',
          session_id: 'session-handoff-1',
          turn_id: 'turn-handoff-1',
          timestamp: '2026-12-06T00:00:00Z',
          details: {
            review_session_ids: ['review-session-42'],
            adapter_keys: ['topic_entity_tag'],
            document_id: 'doc-1',
          },
        },
      ],
    })

    expect(await screen.findByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-session-42',
    )
    view.unmount()

    renderChat({ sessionId: 'session-handoff-1' })
    expect(await screen.findByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-session-42',
    )
  })

  it('attaches multi-session CURATION_HANDOFF_READY links to the same flow turn assistant message', async () => {
    renderChat({
      sessionId: 'session-handoff-multi',
      events: [
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-handoff-multi',
          turn_id: 'turn-multi',
          timestamp: '2026-12-06T00:00:00Z',
          details: {
            output: 'Flow extracted gene and allele annotations.',
            formatter_node_id: 'chat-out',
          },
        },
        {
          type: 'CURATION_HANDOFF_READY',
          session_id: 'session-handoff-multi',
          turn_id: 'turn-multi',
          timestamp: '2026-12-06T00:00:01Z',
          details: {
            review_session_ids: ['review-gene', 'review-allele'],
            adapter_keys: ['gene', 'allele'],
            document_id: 'doc-1',
          },
        },
      ],
    })

    expect(await screen.findByText('Flow extracted gene and allele annotations.')).toBeInTheDocument()
    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open Gene Review' })).toHaveAttribute(
      'href',
      '/curation/review-gene',
    )
    expect(screen.getByRole('link', { name: 'Open Allele Review' })).toHaveAttribute(
      'href',
      '/curation/review-allele',
    )
    expect(screen.getByRole('link', { name: 'Open Curation Queue' })).toHaveAttribute(
      'href',
      '/curation',
    )
    expect(screen.getAllByTestId('curation-handoff-card')).toHaveLength(1)
  })

  it('does not render a curation handoff card when review_session_ids is empty', async () => {
    renderChat({
      sessionId: 'session-handoff-empty',
      events: [
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-handoff-empty',
          turn_id: 'turn-empty',
          timestamp: '2026-12-06T00:00:00Z',
          details: {
            output: 'Flow completed with no review sessions.',
          },
        },
        {
          type: 'CURATION_HANDOFF_READY',
          session_id: 'session-handoff-empty',
          turn_id: 'turn-empty',
          timestamp: '2026-12-06T00:00:01Z',
          details: {
            review_session_ids: [],
            adapter_keys: ['gene'],
          },
        },
      ],
    })

    expect(await screen.findByText('Flow completed with no review sessions.')).toBeInTheDocument()
    expect(screen.queryByTestId('curation-handoff-card')).not.toBeInTheDocument()
  })

  it('restores a curation handoff card from server flow_summary history', async () => {
    const messages = buildRestorableChatMessages([
      {
        message_id: 'summary-handoff-1',
        session_id: 'session-restore-handoff',
        chat_kind: 'assistant_chat',
        role: 'flow',
        message_type: 'flow_summary',
        turn_id: 'turn-restore',
        created_at: '2026-12-06T00:00:00Z',
        content: 'Prepared 1 curation review session.',
        payload_json: {
          curation_handoff: {
            review_session_ids: ['review-restored-1'],
            adapter_keys: ['gene'],
            document_id: 'doc-1',
          },
        },
      },
    ])

    renderChat({
      sessionId: 'session-restore-handoff',
      restoredTranscript: { sessionId: 'session-restore-handoff', messages },
    })

    expect(await screen.findByText('Prepared 1 curation review session.')).toBeInTheDocument()
    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-restored-1',
    )
  })

  it('preserves curation handoff when CURATION_HANDOFF_READY arrives before TEXT_MESSAGE_CONTENT on the same turn', async () => {
    renderChat({
      sessionId: 'session-handoff-before-text',
      events: [
        {
          type: 'CURATION_HANDOFF_READY',
          session_id: 'session-handoff-before-text',
          turn_id: 'turn-before-text',
          timestamp: '2026-12-06T00:00:00Z',
          details: {
            review_session_ids: ['review-preferred-1'],
            adapter_keys: ['gene'],
            document_id: 'doc-1',
          },
        },
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-handoff-before-text',
          turn_id: 'turn-before-text',
          timestamp: '2026-12-06T00:00:01Z',
          content: "Flow 'Gene Flow' completed. Review the generated results above.",
        },
      ],
    })

    expect(
      await screen.findByText("Flow 'Gene Flow' completed. Review the generated results above."),
    ).toBeInTheDocument()
    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-preferred-1',
    )
    expect(screen.getAllByTestId('curation-handoff-card')).toHaveLength(1)
  })

  it('keeps FILE_READY download cards separate from CURATION_HANDOFF_READY on the same turn', async () => {
    renderChat({
      sessionId: 'session-file-and-handoff',
      events: [
        {
          type: 'FILE_READY',
          session_id: 'session-file-and-handoff',
          turn_id: 'turn-file-handoff',
          timestamp: '2026-12-06T00:00:00Z',
          details: {
            file_id: 'file-export-1',
            filename: 'annotations.tsv',
            format: 'tsv',
            download_url: '/api/files/file-export-1/download',
          },
        },
        {
          type: 'CURATION_HANDOFF_READY',
          session_id: 'session-file-and-handoff',
          turn_id: 'turn-file-handoff',
          timestamp: '2026-12-06T00:00:01Z',
          details: {
            review_session_ids: ['review-after-file'],
            adapter_keys: ['gene'],
            document_id: 'doc-1',
          },
        },
      ],
    })

    expect(await screen.findByText('annotations.tsv')).toBeInTheDocument()
    expect(screen.getByText('Ready in Curation Review')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Curation Review' })).toHaveAttribute(
      'href',
      '/curation/review-after-file',
    )
  })

  it('deduplicates FILE_READY download cards when durable replay re-delivers the same file on the turn', async () => {
    const fileEvent = {
      type: 'FILE_READY',
      session_id: 'session-file-replay-dedup',
      turn_id: 'turn-file-replay-dedup',
      timestamp: '2026-12-06T00:00:00Z',
      details: {
        file_id: 'file-reagents-1',
        filename: 'reagents.tsv',
        format: 'tsv',
        download_url: '/api/files/file-reagents-1/download',
        formatter_node_id: 'tsv-node',
      },
    }

    renderChat({
      sessionId: 'session-file-replay-dedup',
      events: [
        fileEvent,
        fileEvent,
        {
          type: 'TEXT_MESSAGE_CONTENT',
          session_id: 'session-file-replay-dedup',
          turn_id: 'turn-file-replay-dedup',
          timestamp: '2026-12-06T00:00:01Z',
          content: 'No re-embedding is needed; the TSV is ready above.',
        },
        {
          type: 'turn_completed',
          session_id: 'session-file-replay-dedup',
          turn_id: 'turn-file-replay-dedup',
          timestamp: '2026-12-06T00:00:02Z',
        },
      ],
    })

    expect(await screen.findByText('No re-embedding is needed; the TSV is ready above.')).toBeInTheDocument()
    expect(screen.getAllByText('reagents.tsv')).toHaveLength(1)
  })

  it('attaches review-and-curate target when restoredTranscript arrives after activeDocument is loaded', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.includes('/api/chat/document')) {
        return new Response(
          JSON.stringify({
            active: true,
            document: {
              id: 'doc-restore-1',
              filename: 'paper.pdf',
              chunk_count: 10,
              vector_count: 10,
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      if (url.includes('/api/chat/conversation')) {
        return new Response(
          JSON.stringify({ message_count: 0, max_messages: 50 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } })
    })

    try {
      const baseProps = {
        sessionId: 'session-restore-ev',
        restoredTranscript: null as ComponentProps<typeof Chat>['restoredTranscript'],
        events: [] as ComponentProps<typeof Chat>['events'],
        eventStreamVersion: 0,
        processedEventCount: 0,
        isLoading: false,
        sendMessage: vi.fn().mockResolvedValue(undefined),
        markEventsProcessed: vi.fn(),
        onSessionChange: vi.fn(),
      }
      const { rerender } = renderChat(baseProps)

      // Wait for activeDocument to hydrate first (mirroring Home -> Review & Curate -> Home).
      expect(await screen.findByRole('button', { name: /Unload paper/i })).toBeInTheDocument()

      const restoredMessages = buildRestorableChatMessages([
        {
          message_id: 'assistant-ev-1',
          session_id: 'session-restore-ev',
          chat_kind: 'assistant_chat',
          role: 'assistant',
          message_type: 'text',
          turn_id: 'turn-ev-1',
          created_at: '2026-12-16T14:00:00Z',
          content: 'Extracted three crb alleles.',
          payload_json: {
            evidence_records: [
              {
                entity: 'crb 11A22',
                verified_quote: 'crb 11A22 caused rhabdomere defects.',
                page: 6,
                section: 'Results',
                chunk_id: 'chunk-crb-1',
                evidence_record_id: 'evidence-crb-1',
              },
            ],
            curation_supported: true,
            curation_agent_key: 'allele_extractor',
            curation_adapter_key: 'allele',
          },
        },
      ])

      rerender(
        <MemoryRouter>
          <Chat
            {...baseProps}
            restoredTranscript={{
              sessionId: 'session-restore-ev',
              messages: restoredMessages,
            }}
          />
        </MemoryRouter>,
      )

      const entityChip = await screen.findByText('crb 11A22')
      expect(entityChip).toBeInTheDocument()
      fireEvent.click(entityChip)
      expect(await screen.findByText(/crb 11A22 caused rhabdomere defects\./)).toBeInTheDocument()
      expect(await screen.findByRole('button', { name: /Review & Curate/i })).toBeInTheDocument()
    } finally {
      fetchMock.mockRestore()
    }
  })

  it('clears stale evidence chips when replayed evidence_summary emits an explicit empty array with curation_supported false', async () => {
    const restoredMessages = buildRestorableChatMessages([
      {
        message_id: 'assistant-stale-ev',
        session_id: 'session-clear-ev',
        chat_kind: 'assistant_chat',
        role: 'assistant',
        message_type: 'text',
        turn_id: 'turn-clear-ev',
        created_at: '2026-12-16T14:00:00Z',
        content: 'Stale response before all records were retired.',
        payload_json: {
          evidence_records: [
            {
              entity: 'w*',
              verified_quote: 'w* served as the genetic control.',
              page: 7,
              section: 'Methods',
              chunk_id: 'chunk-w-star',
              evidence_record_id: 'evidence-w-star',
            },
          ],
          curation_supported: false,
        },
      },
    ])

    const baseProps = {
      sessionId: 'session-clear-ev',
      restoredTranscript: {
        sessionId: 'session-clear-ev',
        messages: restoredMessages,
      },
      events: [] as ComponentProps<typeof Chat>['events'],
      eventStreamVersion: 0,
      processedEventCount: 0,
      isLoading: false,
      sendMessage: vi.fn().mockResolvedValue(undefined),
      markEventsProcessed: vi.fn(),
      onSessionChange: vi.fn(),
    }
    const { rerender } = renderChat(baseProps)
    expect(await screen.findByText('w*')).toBeInTheDocument()

    rerender(
      <MemoryRouter>
        <Chat
          {...baseProps}
          eventStreamVersion={1}
          events={[
            {
              type: 'evidence_summary',
              session_id: 'session-clear-ev',
              turn_id: 'turn-clear-ev',
              timestamp: '2026-12-16T14:01:00Z',
              evidence_records: [],
              curation_supported: false,
            },
          ]}
        />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(screen.queryByText('w*')).not.toBeInTheDocument()
    })
  })

  it('deduplicates replayed FILE_READY and reconciled text against a turn restored from durable history', async () => {
    const answerText = 'No re-embedding is needed; the TSV is ready above.'
    const restoredTranscript = {
      sessionId: 'session-restored-file-replay',
      messages: [
        {
          id: 'db-message-uuid-1',
          role: 'assistant' as const,
          content: 'Generated file: reagents.tsv',
          timestamp: '2026-12-06T00:00:00Z',
          turnId: 'turn-restored-file-replay',
          type: 'file_download' as const,
          fileData: {
            file_id: 'file-reagents-2',
            filename: 'reagents.tsv',
            format: 'tsv',
            download_url: '/api/files/file-reagents-2/download',
            formatter_node_id: 'tsv-node',
          },
        },
        {
          id: 'db-message-uuid-2',
          role: 'assistant' as const,
          content: answerText,
          timestamp: '2026-12-06T00:00:01Z',
          turnId: 'turn-restored-file-replay',
          type: 'text' as const,
        },
      ],
    }
    const baseProps = {
      sessionId: 'session-restored-file-replay',
      restoredTranscript,
      events: [] as ComponentProps<typeof Chat>['events'],
      eventStreamVersion: 0,
      processedEventCount: 0,
      isLoading: false,
      sendMessage: vi.fn().mockResolvedValue(undefined),
      markEventsProcessed: vi.fn(),
      onSessionChange: vi.fn(),
    }
    const { rerender } = renderChat(baseProps)
    expect(await screen.findByText('reagents.tsv')).toBeInTheDocument()
    expect(screen.getByText(answerText)).toBeInTheDocument()

    rerender(
      <MemoryRouter>
        <Chat
          {...baseProps}
          eventStreamVersion={1}
          events={[
            {
              type: 'FILE_READY',
              session_id: 'session-restored-file-replay',
              turn_id: 'turn-restored-file-replay',
              timestamp: '2026-12-06T00:00:01Z',
              details: {
                file_id: 'file-reagents-2',
                filename: 'reagents.tsv',
                format: 'tsv',
                download_url: '/api/files/file-reagents-2/download',
                formatter_node_id: 'tsv-node',
              },
            },
            {
              type: 'TEXT_MESSAGE_CONTENT',
              session_id: 'session-restored-file-replay',
              turn_id: 'turn-restored-file-replay',
              timestamp: '2026-12-06T00:00:02Z',
              content: answerText,
              observer_reconcile: true,
            },
            {
              type: 'turn_completed',
              session_id: 'session-restored-file-replay',
              turn_id: 'turn-restored-file-replay',
              timestamp: '2026-12-06T00:00:03Z',
            },
          ]}
        />
      </MemoryRouter>,
    )

    expect(await screen.findByText(answerText)).toBeInTheDocument()
    expect(screen.getAllByText(answerText)).toHaveLength(1)
    expect(screen.getAllByText('reagents.tsv')).toHaveLength(1)
  })

  it('resumes a completed flow transcript without duplicating stale flow stream events and exposes Feedback on flow_summary', async () => {
    const flowOutput = 'Extracted 3 validated gene candidates for this paper.'
    const markEventsProcessed = vi.fn()
    const restoredMessages = buildRestorableChatMessages([
      {
        message_id: 'user-flow-1',
        session_id: 'session-flow-resume',
        chat_kind: 'assistant_chat',
        role: 'user',
        message_type: 'text',
        turn_id: 'turn-flow-1',
        created_at: '2026-12-16T10:00:00Z',
        content: "Run flow 'Gene Extraction'",
      },
      {
        message_id: 'summary-flow-1',
        session_id: 'session-flow-resume',
        chat_kind: 'assistant_chat',
        role: 'flow',
        message_type: 'flow_summary',
        turn_id: 'turn-flow-1',
        trace_id: 'trace-flow-1',
        created_at: '2026-12-16T10:01:00Z',
        content: flowOutput,
      },
    ])

    renderChat({
      sessionId: 'session-flow-resume',
      restoredTranscript: { sessionId: 'session-flow-resume', messages: restoredMessages },
      eventStreamVersion: 2,
      processedEventCount: 0,
      markEventsProcessed,
      events: [
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-flow-resume',
          turn_id: 'turn-flow-1',
          trace_id: 'trace-flow-1',
          timestamp: '2026-12-16T10:01:00Z',
          details: { output: flowOutput },
        },
        {
          type: 'FLOW_FINISHED',
          session_id: 'session-flow-resume',
          turn_id: 'turn-flow-1',
          status: 'completed',
          timestamp: '2026-12-16T10:01:01Z',
        },
      ],
    })

    const outputNode = await screen.findByText(flowOutput)
    expect(screen.getAllByText(flowOutput)).toHaveLength(1)
    expect(outputNode.closest('.assistant-message')).not.toBeNull()
    expect(outputNode.closest('.user-message')).toBeNull()
    expect(screen.getAllByText('You')).toHaveLength(1)
    expect(screen.getByText('Flow')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Feedback' })).toBeInTheDocument()
    expect(markEventsProcessed).toHaveBeenCalledWith(2, 2)
  })

  it('preserves all 3 outputs of a restored multi-output flow summary when trailing CHAT_OUTPUT_READY events replay from a partial cursor', async () => {
    const fullFlowSummary = 'Output A\n\nOutput B\n\nOutput C'
    const markEventsProcessed = vi.fn()
    const restoredMessages = buildRestorableChatMessages([
      {
        message_id: 'summary-multi-1',
        session_id: 'session-flow-multi-resume',
        chat_kind: 'assistant_chat',
        role: 'flow',
        message_type: 'flow_summary',
        turn_id: 'turn-flow-multi',
        trace_id: 'trace-flow-multi',
        created_at: '2026-12-16T10:02:00Z',
        content: fullFlowSummary,
      },
    ])

    renderChat({
      sessionId: 'session-flow-multi-resume',
      restoredTranscript: { sessionId: 'session-flow-multi-resume', messages: restoredMessages },
      eventStreamVersion: 3,
      processedEventCount: 1,
      markEventsProcessed,
      events: [
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-flow-multi-resume',
          turn_id: 'turn-flow-multi',
          trace_id: 'trace-flow-multi',
          timestamp: '2026-12-16T10:01:00Z',
          details: { formatter_node_id: 'fmt-a', output: 'Output A' },
        },
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-flow-multi-resume',
          turn_id: 'turn-flow-multi',
          trace_id: 'trace-flow-multi',
          timestamp: '2026-12-16T10:01:30Z',
          details: { formatter_node_id: 'fmt-b', output: 'Output B' },
        },
        {
          type: 'CHAT_OUTPUT_READY',
          session_id: 'session-flow-multi-resume',
          turn_id: 'turn-flow-multi',
          trace_id: 'trace-flow-multi',
          timestamp: '2026-12-16T10:02:00Z',
          details: { formatter_node_id: 'fmt-c', output: 'Output C' },
        },
        {
          type: 'FLOW_FINISHED',
          session_id: 'session-flow-multi-resume',
          turn_id: 'turn-flow-multi',
          status: 'completed',
          timestamp: '2026-12-16T10:02:01Z',
        },
      ],
    })

    const summaryEl = await screen.findByText((_content, element) => (
      element?.classList.contains('message-content') === true
      && element.textContent === fullFlowSummary
    ))
    expect(summaryEl.closest('.assistant-message')).not.toBeNull()
    expect(summaryEl.textContent).toContain('Output A')
    expect(summaryEl.textContent).toContain('Output B')
    expect(summaryEl.textContent).toContain('Output C')
    expect(markEventsProcessed).toHaveBeenCalledWith(3, 4)
  })
})

describe('Chat route preference indicator', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    mockAuthState.user = { uid: 'user-1', email: 'curator@example.org' }
    resetChatRoutePreferenceState()
  })

  it('does not show a route indicator when Chat default is Automatic', async () => {
    mockChatFetch({
      chatRoutePreference: {
        mode: 'automatic',
        agent_id: null,
        flow_id: null,
        status: 'available',
        target: null,
      },
    })

    renderChat({ sessionId: 'session-route-auto' })

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/users/me/chat-route-preference',
        { credentials: 'include' },
      )
    })

    expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()
  })

  it('shows the pinned agent above the composer and resets to Automatic in one click', async () => {
    const user = userEvent.setup()
    mockChatFetch({
      chatRoutePreference: {
        mode: 'agent',
        agent_id: 'allele_extractor',
        flow_id: null,
        status: 'available',
        target: {
          id: 'allele_extractor',
          kind: 'agent',
          display_name: 'Allele/Variant Extraction Agent',
          description: 'Extracts alleles',
          category: 'Extraction',
          available: true,
        },
      },
    })

    renderChat({ sessionId: 'session-route-agent' })

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveAttribute('role', 'status')
    expect(indicator).toHaveTextContent('Chat default: Agent · Allele/Variant Extraction Agent')

    await user.click(screen.getByRole('button', { name: 'Switch to Automatic' }))

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/users/me/chat-route-preference',
        { method: 'DELETE', credentials: 'include' },
      )
    })
    await waitFor(() => {
      expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()
    })
  })

  it('shows a warning indicator when the pinned preference is unavailable', async () => {
    mockChatFetch({
      chatRoutePreference: {
        mode: 'flow',
        agent_id: null,
        flow_id: '33333333-3333-4333-8333-333333333333',
        status: 'unavailable',
        target: {
          id: '33333333-3333-4333-8333-333333333333',
          kind: 'flow',
          display_name: 'Archived Flow',
          description: null,
          category: null,
          available: false,
        },
      },
    })

    renderChat({ sessionId: 'session-route-unavailable' })

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveAttribute('role', 'alert')
    expect(indicator).toHaveTextContent('Chat default unavailable: Flow · Archived Flow')
  })

  it('keeps the banner visible and shows an error toast if switching to Automatic fails', async () => {
    const user = userEvent.setup()
    mockChatFetch({
      chatRoutePreference: {
        mode: 'agent',
        agent_id: 'allele_extractor',
        flow_id: null,
        status: 'available',
        target: {
          id: 'allele_extractor',
          kind: 'agent',
          display_name: 'Allele/Variant Extraction Agent',
          description: null,
          category: null,
          available: true,
        },
      },
      clearChatRouteResponse: {
        ok: false,
        status: 500,
        json: async () => ({}),
      } as Response,
    })

    renderChat({ sessionId: 'session-route-reset-error' })

    await screen.findByTestId('chat-route-indicator')
    await user.click(screen.getByRole('button', { name: 'Switch to Automatic' }))

    await waitFor(() => {
      expect(emitGlobalToastMock).toHaveBeenCalledWith({
        message: "We couldn't clear your chat default.",
        severity: 'error',
      })
    })
    expect(screen.getByTestId('chat-route-indicator')).toBeInTheDocument()
  })

  it('updates the composer indicator live when Tools -> Chat default changes', async () => {
    mockChatFetch()

    renderChat({ sessionId: 'session-route-live-sync' })

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        '/api/users/me/chat-route-preference',
        { credentials: 'include' },
      )
    })
    expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()

    act(() => {
      publishChatRoutePreference('user-1', {
        mode: 'flow',
        agent_id: null,
        flow_id: '11111111-1111-4111-8111-111111111111',
        status: 'available',
        target: {
          id: '11111111-1111-4111-8111-111111111111',
          kind: 'flow',
          display_name: 'Paper Review',
          description: null,
          category: null,
          available: true,
        },
      })
    })

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent('Chat default: Flow · Paper Review')

    act(() => {
      publishChatRoutePreference('user-1', {
        mode: 'automatic',
        agent_id: null,
        flow_id: null,
        status: 'available',
        target: null,
      })
    })

    await waitFor(() => {
      expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()
    })
  })

  it('surfaces a retryable warning when loading the chat default fails and recovers on Retry', async () => {
    const user = userEvent.setup()
    let preferenceCalls = 0
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        preferenceCalls += 1
        if (preferenceCalls === 1) {
          return { ok: false, status: 500, json: async () => ({}) } as Response
        }
        return {
          ok: true,
          json: async () => ({
            mode: 'agent',
            agent_id: 'allele_extractor',
            flow_id: null,
            status: 'available',
            target: {
              id: 'allele_extractor',
              kind: 'agent',
              display_name: 'Allele/Variant Extraction Agent',
              description: null,
              category: 'Extraction',
              available: true,
            },
          }),
        } as Response
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    renderChat({ sessionId: 'session-route-load-error' })

    const loadWarning = await screen.findByTestId('chat-route-load-error')
    expect(loadWarning).toHaveAttribute('role', 'alert')
    expect(loadWarning).toHaveTextContent('Could not check your chat default')

    await user.click(screen.getByRole('button', { name: 'Retry' }))

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent('Chat default: Agent · Allele/Variant Extraction Agent')
    expect(screen.queryByTestId('chat-route-load-error')).not.toBeInTheDocument()
  })

  it('blocks message submission while Switch to Automatic is in flight', async () => {
    const user = userEvent.setup()
    const deferredDelete = createDeferredResponse()
    const sendMessage = vi.fn().mockResolvedValue(undefined)

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        if (init?.method === 'DELETE') {
          return deferredDelete.promise
        }
        return {
          ok: true,
          json: async () => ({
            mode: 'agent',
            agent_id: 'allele_extractor',
            flow_id: null,
            status: 'available',
            target: {
              id: 'allele_extractor',
              kind: 'agent',
              display_name: 'Allele/Variant Extraction Agent',
              description: null,
              category: 'Extraction',
              available: true,
            },
          }),
        } as Response
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    renderChat({ sessionId: 'session-route-reset-race', sendMessage })

    await screen.findByTestId('chat-route-indicator')
    const input = screen.getByPlaceholderText('Type your message...')
    await user.type(input, 'Why was this term omitted?')
    const sendButton = screen.getByRole('button', { name: 'Send message' })
    expect(sendButton).toBeEnabled()

    await user.click(screen.getByRole('button', { name: 'Switch to Automatic' }))

    expect(screen.getByRole('button', { name: 'Switching…' })).toBeDisabled()
    expect(sendButton).toBeDisabled()

    fireEvent.keyPress(input, { key: 'Enter', code: 'Enter', charCode: 13 })
    expect(sendMessage).not.toHaveBeenCalled()

    await act(async () => {
      deferredDelete.resolve({
        ok: true,
        json: async () => ({
          mode: 'automatic',
          agent_id: null,
          flow_id: null,
          status: 'available',
          target: null,
        }),
      } as Response)
      await deferredDelete.promise
    })

    await waitFor(() => {
      expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()
      expect(sendButton).toBeEnabled()
    })
  })

  it('notes that follow-ups use Automatic in sessions with an explicit flow run', async () => {
    mockChatFetch({
      chatRoutePreference: {
        mode: 'agent',
        agent_id: 'allele_extractor',
        flow_id: null,
        status: 'available',
        target: {
          id: 'allele_extractor',
          kind: 'agent',
          display_name: 'Allele/Variant Extraction Agent',
          description: null,
          category: 'Extraction',
          available: true,
        },
      },
    })

    const restoredMessages = buildRestorableChatMessages([
      {
        message_id: 'msg-flow-summary-1',
        session_id: 'session-route-explicit-flow',
        chat_kind: 'assistant_chat',
        role: 'flow',
        message_type: 'flow_summary',
        turn_id: 'turn-flow-1',
        trace_id: 'trace-flow-1',
        created_at: '2026-12-21T16:00:00Z',
        content: 'Flow completed.',
      },
    ])

    renderChat({
      sessionId: 'session-route-explicit-flow',
      restoredTranscript: {
        sessionId: 'session-route-explicit-flow',
        messages: restoredMessages,
      },
    })

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent(
      'Chat default: Agent · Allele/Variant Extraction Agent — follow-ups in this flow chat use Automatic',
    )
    expect(screen.getByRole('button', { name: 'Switch to Automatic' })).toBeInTheDocument()
  })

  it('distinguishes preferred-flow FLOW_FINISHED chat runs from explicit Tools flow runs', async () => {
    mockChatFetch({
      chatRoutePreference: {
        mode: 'flow',
        agent_id: null,
        flow_id: '44444444-4444-4444-8444-444444444444',
        status: 'available',
        target: {
          id: '44444444-4444-4444-8444-444444444444',
          kind: 'flow',
          display_name: 'Paper Review',
          description: null,
          category: null,
          available: true,
        },
      },
    })

    renderChat({
      sessionId: 'session-route-preferred-vs-explicit',
      events: [
        {
          type: 'FLOW_FINISHED',
          session_id: 'session-route-preferred-vs-explicit',
          status: 'completed',
          timestamp: '2026-12-21T16:00:00Z',
        },
      ],
    })

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent('Chat default: Flow · Paper Review')
    expect(indicator).not.toHaveTextContent('follow-ups in this flow chat use Automatic')

    // Ordinary preferred-flow chat completion (runKind === 'chat') keeps preferred flow routing.
    act(() => {
      window.dispatchEvent(new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
        detail: {
          sessionId: 'session-route-preferred-vs-explicit',
          runKind: 'chat',
          status: 'completed',
          eventStreamVersion: 1,
        },
      }))
    })
    expect(screen.getByTestId('chat-route-indicator')).not.toHaveTextContent(
      'follow-ups in this flow chat use Automatic',
    )

    // Explicit Tools -> Run failure (runKind === 'flow', status === 'error') persists flow_summary
    // and switches follow-up turns in this session to Automatic.
    act(() => {
      window.dispatchEvent(new CustomEvent(CHAT_RUN_TERMINAL_EVENT, {
        detail: {
          sessionId: 'session-route-preferred-vs-explicit',
          runKind: 'flow',
          status: 'error',
          eventStreamVersion: 2,
        },
      }))
    })

    await waitFor(() => {
      expect(screen.getByTestId('chat-route-indicator')).toHaveTextContent(
        'Chat default: Flow · Paper Review — follow-ups in this flow chat use Automatic',
      )
    })
  })

  it('shares one deferred preference GET between Chat and Tools ChatDefault without clobbering state', async () => {
    const deferredPreference = createDeferredResponse()
    let preferenceGetCount = 0

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        preferenceGetCount += 1
        return deferredPreference.promise
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    const queryClient = createTestQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Chat
            sessionId="session-shared-get"
            events={[]}
            eventStreamVersion={0}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
          <ChatDefault />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    expect(preferenceGetCount).toBe(1)

    await act(async () => {
      deferredPreference.resolve({
        ok: true,
        json: async () => ({
          mode: 'agent',
          agent_id: 'allele_extractor',
          flow_id: null,
          status: 'available',
          target: {
            id: 'allele_extractor',
            kind: 'agent',
            display_name: 'Allele/Variant Extraction Agent',
            description: null,
            category: 'Extraction',
            available: true,
          },
        }),
      } as Response)
      await deferredPreference.promise
    })

    expect(await screen.findByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Agent · Allele/Variant Extraction Agent',
    )
    expect(await screen.findByText('Current: Agent · Allele/Variant Extraction Agent')).toBeInTheDocument()
    expect(preferenceGetCount).toBe(1)
  })

  it('shows the Automatic follow-up note only when a server-accepted explicit flow run is stopped', async () => {
    mockChatFetch({
      chatRoutePreference: {
        mode: 'flow',
        agent_id: null,
        flow_id: '44444444-4444-4444-8444-444444444444',
        status: 'available',
        target: {
          id: '44444444-4444-4444-8444-444444444444',
          kind: 'flow',
          display_name: 'Paper Review',
          description: null,
          category: null,
          available: true,
        },
      },
    })

    const { rerender } = render(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <Chat
            sessionId="session-stop-route"
            events={[
              {
                type: 'STOP_CONFIRMED',
                session_id: 'session-stop-route',
                details: {
                  message: 'Interaction stopped by user',
                  run_kind: 'flow',
                  server_accepted: false,
                },
                timestamp: '2026-12-21T16:00:00Z',
              },
              {
                type: 'STOP_CONFIRMED',
                session_id: 'session-stop-route',
                details: {
                  message: 'Interaction stopped by user',
                  run_kind: 'chat',
                  server_accepted: true,
                },
                timestamp: '2026-12-21T16:00:30Z',
              },
            ]}
            eventStreamVersion={1}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent('Chat default: Flow · Paper Review')
    expect(indicator).not.toHaveTextContent('follow-ups in this flow chat use Automatic')

    rerender(
      <QueryClientProvider client={createTestQueryClient()}>
        <MemoryRouter>
          <Chat
            sessionId="session-stop-route"
            events={[
              {
                type: 'STOP_CONFIRMED',
                session_id: 'session-stop-route',
                details: {
                  message: 'Interaction stopped by user',
                  run_kind: 'flow',
                  server_accepted: true,
                },
                timestamp: '2026-12-21T16:01:00Z',
              },
            ]}
            eventStreamVersion={2}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.getByTestId('chat-route-indicator')).toHaveTextContent(
        'Chat default: Flow · Paper Review — follow-ups in this flow chat use Automatic',
      )
    })
  })

  it('isolates Chat and ChatDefault preference reads when the authenticated user changes during a pending GET', async () => {
    const deferredUser1Pref = createDeferredResponse()
    const deferredUser2Pref = createDeferredResponse()
    let preferenceGetCount = 0

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        preferenceGetCount += 1
        return preferenceGetCount === 1 ? deferredUser1Pref.promise : deferredUser2Pref.promise
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    const queryClient = createTestQueryClient()
    const renderPair = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Chat
            sessionId="session-user-switch-read"
            events={[]}
            eventStreamVersion={0}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
          <ChatDefault />
        </MemoryRouter>
      </QueryClientProvider>
    )

    const { rerender } = render(renderPair())
    // Same-user deduplication: Chat + ChatDefault share one GET for user-1.
    expect(preferenceGetCount).toBe(1)

    // Switch to user-2 while user-1's GET is still pending.
    mockAuthState.user = { uid: 'user-2', email: 'other@example.org' }
    rerender(renderPair())

    // User 2 must issue a separate deduplicated GET rather than joining user 1's promise.
    await waitFor(() => {
      expect(preferenceGetCount).toBe(2)
    })

    // Resolving user 1's stale GET must not deliver user 1's label to user 2.
    await act(async () => {
      deferredUser1Pref.resolve({
        ok: true,
        json: async () => ({
          mode: 'agent',
          agent_id: 'allele_extractor',
          flow_id: null,
          status: 'available',
          target: {
            id: 'allele_extractor',
            kind: 'agent',
            display_name: 'User One Private Agent',
            description: null,
            category: 'Extraction',
            available: true,
          },
        }),
      } as Response)
      await deferredUser1Pref.promise
    })

    expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()
    expect(screen.queryByText(/User One Private Agent/)).not.toBeInTheDocument()

    // Resolving user 2's GET populates both Chat and ChatDefault with user 2's preference.
    await act(async () => {
      deferredUser2Pref.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          mode: 'flow',
          agent_id: null,
          flow_id: '55555555-5555-4555-8555-555555555555',
          status: 'available',
          target: {
            id: '55555555-5555-4555-8555-555555555555',
            kind: 'flow',
            display_name: 'User Two Flow',
            description: null,
            category: null,
            available: true,
          },
        }),
      } as Response)
      await deferredUser2Pref.promise
    })

    expect(await screen.findByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Flow · User Two Flow',
    )
    expect(await screen.findByText('Current: Flow · User Two Flow')).toBeInTheDocument()
    expect(preferenceGetCount).toBe(2)
  })

  it('ignores an in-flight Switch to Automatic reset from the prior user when the user changes in place', async () => {
    const user = userEvent.setup()
    const deferredUser1Delete = createDeferredResponse()
    let preferenceGetCount = 0

    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        if (init?.method === 'DELETE') {
          return deferredUser1Delete.promise
        }
        preferenceGetCount += 1
        if (preferenceGetCount === 1) {
          return {
            ok: true,
            json: async () => ({
              mode: 'agent',
              agent_id: 'allele_extractor',
              flow_id: null,
              status: 'available',
              target: {
                id: 'allele_extractor',
                kind: 'agent',
                display_name: 'User One Agent',
                description: null,
                category: 'Extraction',
                available: true,
              },
            }),
          } as Response
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            mode: 'flow',
            agent_id: null,
            flow_id: '55555555-5555-4555-8555-555555555555',
            status: 'available',
            target: {
              id: '55555555-5555-4555-8555-555555555555',
              kind: 'flow',
              display_name: 'User Two Flow',
              description: null,
              category: null,
              available: true,
            },
          }),
        } as Response
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    const queryClient = createTestQueryClient()
    const renderChatTree = () => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Chat
            sessionId="session-user-switch-reset"
            events={[]}
            eventStreamVersion={0}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>
    )

    const { rerender } = render(renderChatTree())
    expect(await screen.findByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Agent · User One Agent',
    )

    await user.click(screen.getByRole('button', { name: 'Switch to Automatic' }))
    expect(screen.getByRole('button', { name: 'Switching…' })).toBeDisabled()

    // Switch user while user-1's DELETE is still pending.
    mockAuthState.user = { uid: 'user-2', email: 'other@example.org' }
    rerender(renderChatTree())

    expect(await screen.findByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Flow · User Two Flow',
    )
    expect(screen.getByRole('button', { name: 'Switch to Automatic' })).toBeEnabled()

    // Resolving user-1's DELETE must not clear user-2's active flow banner.
    await act(async () => {
      deferredUser1Delete.resolve({
        ok: true,
        json: async () => ({
          mode: 'automatic',
          agent_id: null,
          flow_id: null,
          status: 'available',
          target: null,
        }),
      } as Response)
      await deferredUser1Delete.promise
    })

    expect(screen.getByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Flow · User Two Flow',
    )
  })

  it('surfaces a retryable load warning instead of defaulting to Automatic when a 200 preference GET is malformed', async () => {
    const user = userEvent.setup()
    let preferenceCalls = 0
    vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/health/deep') {
        return {
          ok: true,
          json: async () => ({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        } as Response
      }
      if (url === '/api/users/me/chat-route-preference') {
        preferenceCalls += 1
        if (preferenceCalls === 1) {
          return new Response(JSON.stringify({}), { status: 200 })
        }
        if (preferenceCalls === 2) {
          return new Response(JSON.stringify({
            mode: 'automatic',
            agent_id: null,
            flow_id: null,
            status: 'invalid',
            target: null,
          }), { status: 200 })
        }
        return new Response(JSON.stringify({
          mode: 'agent',
          agent_id: 'allele_extractor',
          flow_id: null,
          status: 'available',
          target: {
            id: 'allele_extractor',
            kind: 'agent',
            display_name: 'Allele/Variant Extraction Agent',
            description: null,
            category: 'Extraction',
            available: true,
          },
        }), { status: 200 })
      }
      if (url === '/api/chat/document') {
        return { ok: true, json: async () => ({ active: false, document: null }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })

    renderChat({ sessionId: 'session-route-malformed-get' })

    const loadWarning = await screen.findByTestId('chat-route-load-error')
    expect(loadWarning).toHaveAttribute('role', 'alert')
    expect(loadWarning).toHaveTextContent('Could not check your chat default')
    expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()

    // Second malformed 200 response keeps the warning visible instead of clearing it.
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => {
      expect(preferenceCalls).toBe(2)
    })
    expect(await screen.findByTestId('chat-route-load-error')).toBeInTheDocument()
    expect(screen.queryByTestId('chat-route-indicator')).not.toBeInTheDocument()

    // Third valid response recovers cleanly.
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    const indicator = await screen.findByTestId('chat-route-indicator')
    expect(indicator).toHaveTextContent('Chat default: Agent · Allele/Variant Extraction Agent')
    expect(screen.queryByTestId('chat-route-load-error')).not.toBeInTheDocument()
  })

  it('keeps confirmed Chat and ChatDefault state intact when a 200 DELETE response is malformed', async () => {
    const user = userEvent.setup()
    mockChatFetch({
      chatRoutePreference: {
        mode: 'agent',
        agent_id: 'allele_extractor',
        flow_id: null,
        status: 'available',
        target: {
          id: 'allele_extractor',
          kind: 'agent',
          display_name: 'Allele/Variant Extraction Agent',
          description: null,
          category: 'Extraction',
          available: true,
        },
      },
      clearChatRouteResponse: new Response(JSON.stringify({}), { status: 200 }),
    })

    const queryClient = createTestQueryClient()
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Chat
            sessionId="session-route-malformed-delete"
            events={[]}
            eventStreamVersion={0}
            processedEventCount={0}
            isLoading={false}
            sendMessage={vi.fn().mockResolvedValue(undefined)}
            markEventsProcessed={vi.fn()}
            onSessionChange={vi.fn()}
          />
          <ChatDefault />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Agent · Allele/Variant Extraction Agent',
    )
    expect(await screen.findByText('Current: Agent · Allele/Variant Extraction Agent')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Switch to Automatic' }))

    await waitFor(() => {
      expect(emitGlobalToastMock).toHaveBeenCalledWith({
        message: "We couldn't clear your chat default.",
        severity: 'error',
      })
    })
    expect(screen.getByTestId('chat-route-indicator')).toHaveTextContent(
      'Chat default: Agent · Allele/Variant Extraction Agent',
    )
    expect(screen.getByText('Current: Agent · Allele/Variant Extraction Agent')).toBeInTheDocument()
  })
})
