import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  AGENT_STUDIO_CHAT_HISTORY_KIND,
  ASSISTANT_CHAT_HISTORY_KIND,
  buildChatHistoryDetailQueryParams,
  buildChatHistoryListQueryParams,
  buildRestorableChatMessages,
  bulkDeleteChatSessions,
  deleteChatSession,
  fetchChatHistoryDetail,
  fetchChatHistoryList,
  renameChatSession,
  updateChatSessionReadingFiles,
} from './chatHistoryApi'

const mockFetch = vi.fn()

describe('chatHistoryApi', () => {
  beforeEach(() => {
    mockFetch.mockReset()
    vi.stubGlobal('fetch', mockFetch)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('serializes list filters into chat history query params', () => {
    const params = buildChatHistoryListQueryParams({
      chatKind: ASSISTANT_CHAT_HISTORY_KIND,
      limit: 50,
      cursor: ' cursor-1 ',
      query: '  TP53 sessions  ',
      documentId: ' doc-1 ',
    })

    expect(params.get('limit')).toBe('50')
    expect(params.get('chat_kind')).toBe('assistant_chat')
    expect(params.get('cursor')).toBe('cursor-1')
    expect(params.get('query')).toBe('TP53 sessions')
    expect(params.get('document_id')).toBe('doc-1')
  })

  it('serializes detail pagination into chat history detail query params', () => {
    const params = buildChatHistoryDetailQueryParams({
      sessionId: 'session-1',
      chatKind: AGENT_STUDIO_CHAT_HISTORY_KIND,
      messageLimit: 25,
      messageCursor: ' message-cursor-2 ',
    })

    expect(params.get('chat_kind')).toBe('agent_studio')
    expect(params.get('message_limit')).toBe('25')
    expect(params.get('message_cursor')).toBe('message-cursor-2')
  })

  it('fetches chat history list responses with credentials included', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          chat_kind: 'assistant_chat',
          total_sessions: 1,
          limit: 10,
          query: 'TP53',
          document_id: null,
          next_cursor: 'cursor-2',
          sessions: [],
        }),
        {
          status: 200,
          headers: {
            'Content-Type': 'application/json',
          },
        },
      ),
    )

    await fetchChatHistoryList({
      chatKind: ASSISTANT_CHAT_HISTORY_KIND,
      limit: 10,
      cursor: 'cursor-1',
      query: 'TP53',
    })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe('/api/chat/history?chat_kind=assistant_chat&limit=10&cursor=cursor-1&query=TP53')
    expect(init?.credentials).toBe('include')
    expect(init?.headers).toBeInstanceOf(Headers)
  })

  it('fetches encoded session detail responses', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          session: {
            session_id: 'session alpha',
            created_at: '2026-04-20T00:00:00Z',
            updated_at: '2026-04-20T00:00:00Z',
            recent_activity_at: '2026-04-20T00:00:00Z',
          },
          active_document: null,
          messages: [],
          message_limit: 25,
          next_message_cursor: null,
        }),
        {
          status: 200,
          headers: {
            'Content-Type': 'application/json',
          },
        },
      ),
    )

    await fetchChatHistoryDetail({
      sessionId: 'session alpha',
      chatKind: AGENT_STUDIO_CHAT_HISTORY_KIND,
      messageLimit: 25,
      messageCursor: 'message-cursor-1',
    })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe(
      '/api/chat/history/session%20alpha?chat_kind=agent_studio&message_limit=25&message_cursor=message-cursor-1',
    )
    expect(init?.credentials).toBe('include')
  })

  it('posts rename payloads as JSON to the chat session endpoint', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          session: {
            session_id: 'session alpha',
            title: 'Renamed session',
            created_at: '2026-04-20T00:00:00Z',
            updated_at: '2026-04-20T00:00:00Z',
            recent_activity_at: '2026-04-20T00:00:00Z',
          },
        }),
        {
          status: 200,
          headers: {
            'Content-Type': 'application/json',
          },
        },
      ),
    )

    await renameChatSession({
      sessionId: 'session alpha',
      title: 'Renamed session',
    })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe('/api/chat/session/session%20alpha')
    expect(init?.method).toBe('PATCH')
    expect(init?.body).toBe(JSON.stringify({ title: 'Renamed session' }))
    expect(init?.headers).toBeInstanceOf(Headers)
    expect((init?.headers as Headers).get('Content-Type')).toBe('application/json')
  })

  it('handles 204 delete responses without attempting JSON parsing', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(null, {
        status: 204,
      }),
    )

    await expect(
      deleteChatSession({
        sessionId: 'session-1',
      }),
    ).resolves.toBeUndefined()

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe('/api/chat/session/session-1')
    expect(init?.method).toBe('DELETE')
  })

  it('surfaces bulk delete API errors', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: 'Failed to delete chat sessions',
        }),
        {
          status: 500,
          headers: {
            'Content-Type': 'application/json',
          },
        },
      ),
    )

    await expect(
      bulkDeleteChatSessions({
        sessionIds: ['session-1', 'session-2'],
      }),
    ).rejects.toThrow('Failed to delete chat sessions')
  })

  it('does not restore malformed flow-step evidence without a flow name', () => {
    const [message] = buildRestorableChatMessages([
      {
        message_id: 'message-1',
        session_id: 'session-1',
        turn_id: 'turn-1',
        chat_kind: 'assistant_chat',
        role: 'flow',
        message_type: 'flow_step_evidence',
        content: 'Flow evidence',
        payload_json: {
          flow_id: 'flow-1',
          flow_run_id: 'run-1',
          step: 1,
          evidence_count: 0,
          total_evidence_records: 0,
        },
        trace_id: null,
        created_at: '2026-07-12T00:00:00Z',
      },
    ])

    expect(message.flowStepEvidence).toBeUndefined()
    expect(message.type).toBe('text')
  })

  it('patches session reading files and restores reading_changed transcript notices', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          session: {
            session_id: 'session alpha',
            chat_kind: 'assistant_chat',
            active_document_id: 'doc-1',
            reading_customized: true,
            reading_document_id: 'doc-1',
            reading_file_ids: ['file-main'],
            created_at: '2026-12-04T00:00:00Z',
            updated_at: '2026-12-04T00:01:00Z',
            recent_activity_at: '2026-12-04T00:01:00Z',
          },
          notice_message: {
            message_id: 'notice-1',
            session_id: 'session alpha',
            chat_kind: 'assistant_chat',
            role: 'assistant',
            message_type: 'reading_changed',
            content: 'Now reading: main.pdf',
            payload_json: {
              document_id: 'doc-1',
              reading_customized: true,
              reading_file_ids: ['file-main'],
              files: [{ file_id: 'file-main', display_name: 'main.pdf', role: 'main' }],
            },
            created_at: '2026-12-04T00:01:00Z',
          },
        }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    )

    const result = await updateChatSessionReadingFiles({
      sessionId: 'session alpha',
      readingCustomized: true,
      readingFileIds: ['file-main'],
      documentId: 'doc-1',
      recordNotice: true,
    })

    const [url, init] = mockFetch.mock.calls[0]
    expect(String(url)).toBe('/api/chat/session/session%20alpha/reading-files')
    expect(init?.method).toBe('PATCH')
    expect(init?.credentials).toBe('include')
    expect(JSON.parse(String(init?.body))).toEqual({
      reading_customized: true,
      reading_file_ids: ['file-main'],
      document_id: 'doc-1',
      record_notice: true,
    })

    const restored = buildRestorableChatMessages([result.notice_message!])
    expect(restored).toHaveLength(1)
    expect(restored[0]).toMatchObject({
      id: 'notice-1',
      role: 'assistant',
      type: 'reading_changed',
      content: 'Now reading: main.pdf',
      readingNotice: {
        documentId: 'doc-1',
        readingCustomized: true,
        readingFileIds: ['file-main'],
        files: [{ fileId: 'file-main', displayName: 'main.pdf', role: 'main' }],
      },
    })
  })
})


it('restores a failed summary with durable saved results as a failed turn', () => {
  const messages = buildRestorableChatMessages([{
    message_id: 'partial-1', session_id: 'session-1', chat_kind: 'assistant_chat',
    role: 'assistant', message_type: 'text', content: 'Extraction saved; summary failed.',
    turn_id: 'turn-1', trace_id: 'trace-1', created_at: '2026-10-08T15:46:28Z',
    payload_json: { terminal_state: 'turn_failed', terminal_message: 'Use Review & Curate.' },
  }])
  expect(messages[0]).toMatchObject({
    terminalState: 'turn_failed', terminalMessage: 'Use Review & Curate.',
    content: 'Extraction saved; summary failed.',
  })
})


it('restores an interrupted turn without presenting it as completed', () => {
  const messages = buildRestorableChatMessages([{
    message_id: 'interrupted', session_id: 'session-1', chat_kind: 'assistant_chat',
    role: 'assistant', message_type: 'text', content: 'Partial response',
    turn_id: 'turn-1', created_at: '2026-10-14T00:00:00Z',
    payload_json: { terminal_state: 'turn_interrupted', terminal_message: 'Request interrupted; try again later.' },
  }])
  expect(messages[0]).toMatchObject({ terminalState: 'turn_interrupted', terminalMessage: 'Request interrupted; try again later.' })
})


it('restores authoritative review status independently of completion prose', () => {
  const review = { pending_count: 1, results: [{ result_ref: 'saved', episode_id: 'episode', ready: false }] }
  const [message] = buildRestorableChatMessages([{
    message_id: 'review', session_id: 'session', chat_kind: 'assistant_chat', role: 'assistant',
    message_type: 'text', content: 'Everything is complete!', turn_id: 'turn', created_at: '2026-10-24T00:00:00Z',
    payload_json: { validation_review: review },
  }])
  expect(message.validationReview).toEqual(review)
  expect(message.validationReviewSnapshot).toBe(true)
})


it.each([
  { included: 1, left_out: 2, included_keys: ['extract|result|pending_ref_id:x'] },
  { included: 0, left_out: 2, included_keys: [] },
  { included: 0, left_out: 2 },
])('restores the saved membership of a file card: %j', (setAside) => {
  const [message] = buildRestorableChatMessages([{
    message_id: 'file', session_id: 'session-1', chat_kind: 'assistant_chat', role: 'assistant',
    message_type: 'file_download', content: 'Generated file: reagents.tsv', turn_id: 'turn-1',
    created_at: '2026-11-19T00:00:00Z',
    payload_json: { type: 'FILE_READY', details: {
      file_id: 'file-1', filename: 'reagents.tsv', format: 'tsv', download_url: '/api/files/file-1/download',
      formatter_node_id: 'tsv-node', flow_run_id: 'run-1', document_id: 'doc-1', set_aside: setAside,
    } },
  }])
  expect(message.fileData).toMatchObject({
    formatter_node_id: 'tsv-node', flow_run_id: 'run-1', document_id: 'doc-1', set_aside: setAside,
  })
})


it.each([
  { included: 0, left_out: 2, included_keys: [] },
  { included: 0, left_out: 2 },
])('preserves empty and historical chat table memberships on server restore: %j', (counts) => {
  const [message] = buildRestorableChatMessages([{
    message_id: 'summary', session_id: 'session', chat_kind: 'assistant_chat', role: 'assistant',
    message_type: 'text', content: 'Table', turn_id: 'turn', created_at: '2026-11-23T00:00:00Z',
    payload_json: { set_aside_notices: [{
      formatter_node_id: 'table', flow_run_id: 'run', document_id: 'doc', content_end_utf16: 5, set_aside: counts,
    }] },
  }])
  expect(message.setAsideNotices).toEqual([{
    outputKey: 'table', flowRunId: 'run', documentId: 'doc', contentEnd: 5, counts,
  }])
})

it('restores curationHandoff metadata from persisted flow_summary payloads and skips empty session lists', () => {
  const [withHandoff, withEmptyHandoff] = buildRestorableChatMessages([
    {
      message_id: 'flow-summary-1',
      session_id: 'session-1',
      chat_kind: 'assistant_chat',
      role: 'flow',
      message_type: 'flow_summary',
      content: 'Prepared 2 curation review sessions.',
      turn_id: 'turn-1',
      created_at: '2026-12-06T00:00:00Z',
      payload_json: {
        curation_handoff: {
          review_session_ids: ['review-1', 'review-2'],
          adapter_keys: ['gene', 'allele'],
          document_id: 'doc-1',
        },
      },
    },
    {
      message_id: 'flow-summary-2',
      session_id: 'session-1',
      chat_kind: 'assistant_chat',
      role: 'flow',
      message_type: 'flow_summary',
      content: 'No final user-visible output was emitted.',
      turn_id: 'turn-2',
      created_at: '2026-12-06T00:01:00Z',
      payload_json: {
        curation_handoff: {
          review_session_ids: [],
          adapter_keys: ['gene'],
        },
      },
    },
  ])

  expect(withHandoff.curationHandoff).toEqual({
    reviewSessionIds: ['review-1', 'review-2'],
    adapterKeys: ['gene', 'allele'],
    documentId: 'doc-1',
  })
  expect(withEmptyHandoff.curationHandoff).toBeUndefined()
})
