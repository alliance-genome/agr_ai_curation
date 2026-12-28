import type { ComponentProps } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import type { ChatReadingSummary } from '@/components/documents/FileReadingMenu'
import { showPaperFilesInViewer } from '@/components/pdfViewer/pdfEvents'
import type { ViewerFile, ViewerFilesPayload } from '@/components/pdfViewer/viewerFiles'
import { paperFilesQueryKey } from '@/components/weaviate/DocumentFilesSection'
import { buildRestorableChatMessages } from '@/services/chatHistoryApi'
import { resetChatRoutePreferenceState } from '@/services/chatRoutePreferenceService'

import Chat from '../Chat'

const emitGlobalToastMock = vi.fn()
const mockAuthState = {
  user: { uid: 'user-1', email: 'curator@example.org' },
}

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => mockAuthState,
}))

vi.mock('@/lib/globalNotifications', () => ({
  emitGlobalToast: (detail: unknown) => emitGlobalToastMock(detail),
}))

const DOC_ID = 'doc-reading-1'
const SESSION_ID = 'session-reading-1'

const MAIN_FILE: ViewerFile = {
  file_id: '11111111-0000-0000-0000-000000000001',
  role: 'main',
  display_name: 'smith_2026_main.pdf',
  display_mode: 'local_pdf',
  status: 'ready',
  tab_order: 0,
  page_count: 10,
  content_url: `/api/pdf-viewer/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000001/content`,
  download_url: `/api/weaviate/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000001/download`,
  text_url: null,
}

const SUPP_1: ViewerFile = {
  file_id: '11111111-0000-0000-0000-000000000002',
  role: 'supplement',
  display_name: 'Table_S1.csv',
  display_mode: 'text',
  status: 'ready',
  tab_order: 1,
  page_count: null,
  content_url: null,
  download_url: `/api/weaviate/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000002/download`,
  text_url: `/api/pdf-viewer/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000002/text`,
}

const SUPP_2: ViewerFile = {
  file_id: '11111111-0000-0000-0000-000000000003',
  role: 'supplement',
  display_name: 'Table_S2_Newly_Added.tsv',
  display_mode: 'text',
  status: 'ready',
  tab_order: 2,
  page_count: null,
  content_url: null,
  download_url: `/api/weaviate/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000003/download`,
  text_url: `/api/pdf-viewer/documents/${DOC_ID}/files/11111111-0000-0000-0000-000000000003/text`,
}

interface PatchRequestCapture {
  url: string
  body: Record<string, unknown>
}

function setupFetchMocks(options?: {
  files?: ViewerFile[]
  failPatchWith?: string
}) {
  let currentFiles = options?.files ?? [MAIN_FILE, SUPP_1]
  const patchCalls: PatchRequestCapture[] = []
  let noticeSeq = 0

  vi.mocked(global.fetch).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)

    if (url === '/health/deep') {
      return new Response(
        JSON.stringify({ services: { weaviate: 'connected', curation_db: 'connected' } }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    if (url === '/api/chat/conversation') {
      return new Response(
        JSON.stringify({ is_active: true, conversation_id: SESSION_ID, memory_stats: null, message: 'ok' }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    if (url === '/api/users/me/chat-route-preference') {
      return new Response(
        JSON.stringify({
          mode: 'automatic',
          agent_id: null,
          flow_id: null,
          status: 'available',
          target: null,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    if (url === '/api/chat/document') {
      return new Response(
        JSON.stringify({
          active: true,
          document: { id: DOC_ID, filename: MAIN_FILE.display_name },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    if (url === `/api/pdf-viewer/documents/${DOC_ID}`) {
      return new Response(
        JSON.stringify({ filename: MAIN_FILE.display_name, page_count: 10 }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    if (url === `/api/pdf-viewer/documents/${DOC_ID}/files`) {
      const payload: ViewerFilesPayload = {
        document_id: DOC_ID,
        files: currentFiles,
      }
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
      const parsedBody = JSON.parse(String(init.body)) as Record<string, unknown>
      patchCalls.push({ url, body: parsedBody })

      if (options?.failPatchWith) {
        return new Response(JSON.stringify({ detail: options.failPatchWith }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        })
      }

      const fileIds = Array.isArray(parsedBody.reading_file_ids)
        ? (parsedBody.reading_file_ids as string[])
        : []
      const selectedFiles = currentFiles.filter((file) => fileIds.includes(file.file_id))
      const noticeMessage = parsedBody.record_notice
        ? {
            message_id: `notice-${++noticeSeq}`,
            session_id: SESSION_ID,
            chat_kind: 'assistant_chat',
            role: 'assistant',
            message_type: 'reading_changed',
            content: selectedFiles.length
              ? `Now reading: ${selectedFiles.map((file) => file.display_name).join(', ')}`
              : 'Now reading: Nothing selected',
            payload_json: {
              document_id: DOC_ID,
              reading_customized: true,
              reading_file_ids: fileIds,
              files: selectedFiles.map((file) => ({
                file_id: file.file_id,
                display_name: file.display_name,
                role: file.role,
              })),
            },
            created_at: '2026-12-04T12:05:00Z',
          }
        : null

      return new Response(
        JSON.stringify({
          session: {
            session_id: SESSION_ID,
            chat_kind: 'assistant_chat',
            active_document_id: DOC_ID,
            reading_customized: Boolean(parsedBody.reading_customized),
            reading_document_id: parsedBody.reading_customized ? DOC_ID : null,
            reading_file_ids: parsedBody.reading_customized ? fileIds : null,
            created_at: '2026-12-04T12:00:00Z',
            updated_at: '2026-12-04T12:05:00Z',
            recent_activity_at: '2026-12-04T12:05:00Z',
          },
          notice_message: noticeMessage,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }

    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  })

  return {
    patchCalls,
    setFiles: (nextFiles: ViewerFile[]) => {
      currentFiles = nextFiles
    },
  }
}

function renderReadingChat(props?: Partial<ComponentProps<typeof Chat>>) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  })
  const sendMessage = props?.sendMessage ?? vi.fn().mockResolvedValue(undefined)
  const onReadingSummaryChange = props?.onReadingSummaryChange ?? vi.fn()
  const mergedProps: ComponentProps<typeof Chat> = {
    sessionId: SESSION_ID,
    events: [],
    eventStreamVersion: 0,
    processedEventCount: 0,
    isLoading: false,
    sendMessage,
    markEventsProcessed: vi.fn(),
    onSessionChange: vi.fn(),
    onReadingSummaryChange,
    ...props,
  }

  const view = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Chat {...mergedProps} />
      </MemoryRouter>
    </QueryClientProvider>,
  )

  return {
    ...view,
    queryClient,
    sendMessage,
    onReadingSummaryChange,
    rerenderChat: (nextProps?: Partial<ComponentProps<typeof Chat>>) => {
      view.rerender(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter>
            <Chat {...mergedProps} {...nextProps} />
          </MemoryRouter>
        </QueryClientProvider>,
      )
    },
  }
}

describe('Chat Reading menu integration', () => {
  beforeEach(() => {
    localStorage.clear()
    resetChatRoutePreferenceState()
    emitGlobalToastMock.mockReset()
    Element.prototype.scrollIntoView = vi.fn()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('unticking all files to 0 shows Nothing selected warning, disables Send, and notifies Home/Flows summary', async () => {
    const user = userEvent.setup()
    const { patchCalls } = setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const summaries: Array<ChatReadingSummary | null> = []
    const { sendMessage } = renderReadingChat({
      onReadingSummaryChange: (summary) => summaries.push(summary),
    })

    const readingButton = await screen.findByRole('button', { name: /Reading: Both files/i })
    expect(screen.getByRole('button', { name: 'Unload paper' })).toBeInTheDocument()

    // Open Reading menu and untick both files all the way to 0.
    await user.click(readingButton)
    const menu = screen.getByRole('menu', { name: 'Reading files' })
    await user.click(within(menu).getByText(MAIN_FILE.display_name))
    await user.click(within(menu).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    expect(screen.getByRole('button', { name: /Reading: Nothing selected/i })).toHaveAttribute(
      'data-reading-empty',
      'true',
    )
    expect(screen.getByText('Select at least one file in Reading to continue.')).toBeInTheDocument()

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Should not send while nothing is selected')
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()

    await user.keyboard('{Enter}')
    expect(sendMessage).not.toHaveBeenCalled()

    await waitFor(() => {
      expect(patchCalls).toHaveLength(2)
    })
    expect(patchCalls[1]?.body).toEqual({
      reading_customized: true,
      reading_file_ids: [],
      document_id: DOC_ID,
      record_notice: false,
    })

    const latestSummary = summaries[summaries.length - 1]
    expect(latestSummary).toMatchObject({
      documentId: DOC_ID,
      label: 'Nothing selected',
      isEmptySelection: true,
      selectedFileIds: [],
    })
  })

  it('locks the Reading menu while a chat turn or flow is streaming', async () => {
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const { rerenderChat } = renderReadingChat({ isLoading: false })

    const readingButton = await screen.findByRole('button', { name: /Reading: Both files/i })
    expect(readingButton).toBeEnabled()

    rerenderChat({ isLoading: true })
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeDisabled()

    rerenderChat({ isLoading: false })
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeEnabled()
  })

  it('records and displays centered Now reading dividers for mid-chat changes and restored notices', async () => {
    const user = userEvent.setup()
    const { patchCalls } = setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const restoredMessages = buildRestorableChatMessages([
      {
        message_id: 'msg-user-1',
        session_id: SESSION_ID,
        chat_kind: 'assistant_chat',
        role: 'user',
        message_type: 'text',
        content: 'What genes are mentioned?',
        created_at: '2026-12-04T12:00:00Z',
      },
      {
        message_id: 'msg-notice-persisted',
        session_id: SESSION_ID,
        chat_kind: 'assistant_chat',
        role: 'assistant',
        message_type: 'reading_changed',
        content: `Now reading: ${SUPP_1.display_name}`,
        payload_json: {
          document_id: DOC_ID,
          reading_customized: true,
          reading_file_ids: [SUPP_1.file_id],
          files: [
            {
              file_id: SUPP_1.file_id,
              display_name: SUPP_1.display_name,
              role: 'supplement',
            },
          ],
        },
        created_at: '2026-12-04T12:01:00Z',
      },
    ])

    renderReadingChat({
      restoredTranscript: {
        sessionId: SESSION_ID,
        messages: restoredMessages,
      },
      restoredSessionReading: {
        sessionId: SESSION_ID,
        customized: true,
        documentId: DOC_ID,
        fileIds: [SUPP_1.file_id],
      },
    })

    // Persisted divider renders immediately alongside restored Reading selection.
    expect(await screen.findByRole('button', { name: /Reading: Table_S1\.csv/i })).toBeInTheDocument()
    const initialDividers = screen.getAllByTestId('reading-changed-divider')
    expect(initialDividers).toHaveLength(1)
    expect(initialDividers[0]).toHaveTextContent('Now reading: Table_S1.csv')

    // Change Reading mid-chat to include main paper as well -> backend persists and returns notice.
    await user.click(screen.getByRole('button', { name: /Reading: Table_S1\.csv/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(MAIN_FILE.display_name))

    await waitFor(() => {
      expect(patchCalls).toHaveLength(1)
      expect(screen.getAllByTestId('reading-changed-divider')).toHaveLength(2)
    })
    expect(patchCalls[0]?.body).toEqual({
      reading_customized: true,
      reading_file_ids: [MAIN_FILE.file_id, SUPP_1.file_id],
      document_id: DOC_ID,
      record_notice: true,
    })
    const liveDivider = screen.getAllByTestId('reading-changed-divider')[1]
    expect(liveDivider).toHaveTextContent('Now reading: 2 files')
    expect(liveDivider).toHaveAttribute(
      'title',
      `Now reading: ${MAIN_FILE.display_name} (main paper), ${SUPP_1.display_name}`,
    )

    // Adding a 3rd supplement later does not rewrite the historical divider label.
    act(() => {
      showPaperFilesInViewer(DOC_ID, [MAIN_FILE, SUPP_1, SUPP_2], {
        refreshOnlyIfOpen: true,
        broadcast: false,
      })
    })
    expect(screen.getAllByTestId('reading-changed-divider')[1]).toHaveTextContent('Now reading: 2 files')
  })

  it('keeps newly added Library supplements unticked after customization, and ticked before customization', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const { queryClient } = renderReadingChat()

    expect(await screen.findByRole('button', { name: /Reading: Both files/i })).toBeInTheDocument()

    // Before customization: adding a supplement via shared paperFilesQueryKey automatically ticks it.
    act(() => {
      queryClient.setQueryData<ViewerFilesPayload>(paperFilesQueryKey(DOC_ID), {
        document_id: DOC_ID,
        files: [MAIN_FILE, SUPP_1, SUPP_2],
      })
    })
    expect(await screen.findByRole('button', { name: /Reading: All 3 files/i })).toBeInTheDocument()

    // Customize Reading to only Main paper.
    await user.click(screen.getByRole('button', { name: /Reading: All 3 files/i }))
    const menu = screen.getByRole('menu', { name: 'Reading files' })
    await user.click(within(menu).getByText(SUPP_1.display_name))
    await user.click(within(menu).getByText(SUPP_2.display_name))
    await user.keyboard('{Escape}')

    expect(await screen.findByRole('button', { name: /Reading: Main paper/i })).toBeInTheDocument()

    // Now a brand new supplement arrives from Library via viewer refresh event -> stays UNTICKED!
    const SUPP_3: ViewerFile = {
      ...SUPP_2,
      file_id: '11111111-0000-0000-0000-000000000004',
      display_name: 'Table_S3_Brand_New.csv',
      tab_order: 3,
    }
    act(() => {
      showPaperFilesInViewer(DOC_ID, [MAIN_FILE, SUPP_1, SUPP_2, SUPP_3], {
        refreshOnlyIfOpen: true,
        broadcast: false,
      })
    })

    // Button still reads Main paper (the new supplement was NOT auto-ticked).
    expect(screen.getByRole('button', { name: /Reading: Main paper/i })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Reading: Main paper/i }))
    const updatedMenu = screen.getByRole('menu', { name: 'Reading files' })
    expect(within(updatedMenu).getByRole('checkbox', { name: MAIN_FILE.display_name })).toBeChecked()
    expect(within(updatedMenu).getByRole('checkbox', { name: SUPP_3.display_name })).not.toBeChecked()
  })

  it('rolls back optimistic Reading changes and surfaces errors when PATCH fails', async () => {
    const user = userEvent.setup()
    setupFetchMocks({
      files: [MAIN_FILE, SUPP_1],
      failPatchWith: 'Database write failed',
    })
    renderReadingChat()

    await user.click(await screen.findByRole('button', { name: /Reading: Both files/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    // Error is surfaced clearly and selection rolls back to Both files.
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Database write failed')
    })
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeInTheDocument()
    expect(emitGlobalToastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        message: 'Database write failed',
        severity: 'error',
      }),
    )
  })

  it('aborts Send and preserves draft when a narrowing PATCH fails, then allows subsequent valid sends', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    let rejectPatch!: (value: Response) => void
    const pendingPatch = new Promise<Response>((resolve) => {
      rejectPatch = resolve
    })

    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
        return pendingPatch
      }
      return baseFetch(input, init)
    })

    const { sendMessage } = renderReadingChat()
    await user.click(await screen.findByRole('button', { name: /Reading: Both files/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Analyze only the main paper')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    // Still waiting on PATCH; message not sent yet.
    expect(sendMessage).not.toHaveBeenCalled()

    await act(async () => {
      rejectPatch(
        new Response(JSON.stringify({ detail: 'Reading PATCH failed' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
    })

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Reading PATCH failed')
    })
    // Narrowing failed -> send aborted and draft preserved!
    expect(sendMessage).not.toHaveBeenCalled()
    expect(textarea).toHaveValue('Analyze only the main paper')
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeInTheDocument()

    // Subsequent send with no pending PATCH succeeds normally on the confirmed selection.
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledTimes(1)
    })
    expect(sendMessage).toHaveBeenCalledWith(
      'Analyze only the main paper',
      SESSION_ID,
      expect.objectContaining({ turnId: expect.any(String) }),
    )
  })

  it('aborts Send and preserves draft when recovering from empty selection PATCH fails', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    let resolvePatch!: (value: Response) => void
    const pendingPatch = new Promise<Response>((resolve) => {
      resolvePatch = resolve
    })

    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
        return pendingPatch
      }
      return baseFetch(input, init)
    })

    const { sendMessage } = renderReadingChat({
      restoredSessionReading: {
        sessionId: SESSION_ID,
        boundDocumentId: DOC_ID,
        customized: true,
        documentId: DOC_ID,
        fileIds: [],
      },
    })

    // Starts empty: Send is disabled.
    const readingButton = await screen.findByRole('button', { name: /Reading: Nothing selected/i })
    expect(screen.getByText('Select at least one file in Reading to continue.')).toBeInTheDocument()

    // Optimistically tick main paper back on while PATCH is pending.
    await user.click(readingButton)
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(MAIN_FILE.display_name))
    await user.keyboard('{Escape}')

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Try sending while recovery PATCH fails')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    expect(sendMessage).not.toHaveBeenCalled()

    await act(async () => {
      resolvePatch(
        new Response(JSON.stringify({ detail: 'Recovery PATCH failed' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
    })

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Reading: Nothing selected/i })).toBeInTheDocument()
    })
    expect(sendMessage).not.toHaveBeenCalled()
    expect(textarea).toHaveValue('Try sending while recovery PATCH fails')
  })

  it('deduplicates rapid double-Enter submissions while a slow Reading PATCH is in flight', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    let resolvePatch!: (value: Response) => void
    const pendingPatch = new Promise<Response>((resolve) => {
      resolvePatch = resolve
    })

    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
        return pendingPatch
      }
      return baseFetch(input, init)
    })

    const { sendMessage } = renderReadingChat()
    await user.click(await screen.findByRole('button', { name: /Reading: Both files/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Single submission please')
    await user.keyboard('{Enter}{Enter}')

    expect(sendMessage).not.toHaveBeenCalled()

    await act(async () => {
      resolvePatch(
        new Response(
          JSON.stringify({
            session: {
              session_id: SESSION_ID,
              chat_kind: 'assistant_chat',
              active_document_id: DOC_ID,
              reading_customized: true,
              reading_document_id: DOC_ID,
              reading_file_ids: [MAIN_FILE.file_id],
              created_at: '2026-12-04T12:00:00Z',
              updated_at: '2026-12-04T12:05:00Z',
              recent_activity_at: '2026-12-04T12:05:00Z',
            },
            notice_message: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    })

    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledTimes(1)
    })
    expect(screen.getAllByText('Single submission please')).toHaveLength(1)
  })

  it('keeps Send disabled for restored explicit empty selection while paper files are still loading', async () => {
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const neverResolvingFiles = new Promise<Response>(() => {})
    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/pdf-viewer/documents/${DOC_ID}/files`) {
        return neverResolvingFiles
      }
      return baseFetch(input, init)
    })

    renderReadingChat({
      restoredSessionReading: {
        sessionId: SESSION_ID,
        boundDocumentId: DOC_ID,
        customized: true,
        documentId: DOC_ID,
        fileIds: [],
      },
    })

    expect(await screen.findByText('Select at least one file in Reading to continue.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
  })

  it('disables the Reading menu when session is missing or bound to a different paper', async () => {
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const { rerenderChat } = renderReadingChat({
      sessionId: 'session-other',
      restoredSessionReading: {
        sessionId: 'session-other',
        boundDocumentId: 'doc-different',
        customized: false,
        documentId: null,
        fileIds: null,
      },
    })

    expect(await screen.findByRole('button', { name: /Reading: Both files/i })).toBeDisabled()

    rerenderChat({
      sessionId: null,
      restoredSessionReading: null,
    })
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeDisabled()
  })

  it('blocks Chat sends with a distinct warning when paper files fail to load', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/pdf-viewer/documents/${DOC_ID}/files`) {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: 'Files service down' }), {
            status: 500,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return baseFetch(input, init)
    })

    const { sendMessage } = renderReadingChat()

    expect(
      await screen.findByText('Unable to load files for Reading. Retry in the chat header to continue.'),
    ).toBeInTheDocument()
    expect(
      screen.queryByText('Select at least one file in Reading to continue.'),
    ).not.toBeInTheDocument()

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Blocked until files load')
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
    await user.keyboard('{Enter}')
    expect(sendMessage).not.toHaveBeenCalled()
  })

  it('aborts a queued send when paper unload starts while a Reading PATCH is still in flight', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    let resolvePatch!: (value: Response) => void
    const pendingPatch = new Promise<Response>((resolve) => {
      resolvePatch = resolve
    })
    let resolveUnload!: (value: Response) => void
    const pendingUnload = new Promise<Response>((resolve) => {
      resolveUnload = resolve
    })

    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      const url = String(input)
      if (url === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
        return pendingPatch
      }
      if (url === '/api/chat/document' && init?.method === 'DELETE') {
        return pendingUnload
      }
      return baseFetch(input, init)
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)

    const { sendMessage } = renderReadingChat()
    await user.click(await screen.findByRole('button', { name: /Reading: Both files/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'Queued before unload')
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    expect(sendMessage).not.toHaveBeenCalled()

    // Start unloading paper BEFORE the PATCH finishes (DELETE stays in-flight too).
    await user.click(screen.getByRole('button', { name: /Unload paper/i }))

    await act(async () => {
      resolvePatch(
        new Response(
          JSON.stringify({
            session: {
              session_id: SESSION_ID,
              chat_kind: 'assistant_chat',
              active_document_id: DOC_ID,
              reading_customized: true,
              reading_document_id: DOC_ID,
              reading_file_ids: [MAIN_FILE.file_id],
              created_at: '2026-12-04T12:00:00Z',
              updated_at: '2026-12-04T12:05:00Z',
              recent_activity_at: '2026-12-04T12:05:00Z',
            },
            notice_message: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    })
    await Promise.resolve()
    expect(sendMessage).not.toHaveBeenCalled()
    expect(
      within(screen.getByTestId('messages-container')).queryByText('Queued before unload'),
    ).not.toBeInTheDocument()
    expect(textarea).toHaveValue('Queued before unload')

    await act(async () => {
      resolveUnload(new Response(JSON.stringify({ ok: true }), { status: 200 }))
    })
  })

  it('preserves newer draft edits typed while waiting on a slow Reading PATCH', async () => {
    const user = userEvent.setup()
    setupFetchMocks({ files: [MAIN_FILE, SUPP_1] })
    let resolvePatch!: (value: Response) => void
    const pendingPatch = new Promise<Response>((resolve) => {
      resolvePatch = resolve
    })

    const baseFetch = vi.mocked(global.fetch).getMockImplementation()!
    vi.mocked(global.fetch).mockImplementation((input, init) => {
      if (String(input) === `/api/chat/session/${SESSION_ID}/reading-files` && init?.method === 'PATCH') {
        return pendingPatch
      }
      return baseFetch(input, init)
    })

    const { sendMessage } = renderReadingChat()
    await user.click(await screen.findByRole('button', { name: /Reading: Both files/i }))
    await user.click(within(screen.getByRole('menu', { name: 'Reading files' })).getByText(SUPP_1.display_name))
    await user.keyboard('{Escape}')

    const textarea = screen.getByPlaceholderText('Type your message...')
    await user.type(textarea, 'First question')
    await user.click(screen.getByRole('button', { name: 'Send message' }))

    // User continues typing a follow-up while the PATCH is still in-flight.
    await user.type(textarea, ' and follow-up notes')

    await act(async () => {
      resolvePatch(
        new Response(
          JSON.stringify({
            session: {
              session_id: SESSION_ID,
              chat_kind: 'assistant_chat',
              active_document_id: DOC_ID,
              reading_customized: true,
              reading_document_id: DOC_ID,
              reading_file_ids: [MAIN_FILE.file_id],
              created_at: '2026-12-04T12:00:00Z',
              updated_at: '2026-12-04T12:05:00Z',
              recent_activity_at: '2026-12-04T12:05:00Z',
            },
            notice_message: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    })

    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith(
        'First question',
        SESSION_ID,
        expect.objectContaining({ turnId: expect.any(String) }),
      )
    })
    // Newer draft text typed during the wait is NOT erased!
    expect(textarea).toHaveValue('First question and follow-up notes')
  })
})
