import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ThemeProvider } from '@mui/material/styles'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import BatchPage, { mapBatchDocument, parseCreatedBatchResponse, readBatchSetAside, requireBatchResultFiles } from './BatchPage'
import { createAppTheme } from '../theme'
import { DEFAULT_FLOW_LIST_PAGE_SIZE } from '@/services/agentStudioService'
import { buildBatchAuditStorageKey } from '@/lib/aiCurationLocalCache'
import { LIBRARY_REMOVE_TEXT } from '@/components/weaviate/paperFileReasonText'
import { submitFeedback } from '@/services/feedbackService'

const openCurationWorkspaceMock = vi.fn()

vi.mock('@/features/curation/navigation/openCurationWorkspace', async () => {
  const actual = await vi.importActual<typeof import('@/features/curation/navigation/openCurationWorkspace')>(
    '@/features/curation/navigation/openCurationWorkspace',
  )
  return {
    ...actual,
    openCurationWorkspace: (options: unknown) => openCurationWorkspaceMock(options),
  }
})

vi.mock('@/components/AuditPanel', () => ({
  default: ({ initialEvents }: { initialEvents: Array<{ id: string; type: string; details: { message?: string; friendlyName?: string } }> }) => (
    <div data-testid="audit-panel" data-event-count={initialEvents.length}>
      {initialEvents
        .filter((event) => event.type === 'DOMAIN_WARNING')
        .map((event) => <div key={event.id} data-testid="audit-warning">{event.details.message}</div>)}
      {initialEvents.map((event) => (
        <div key={event.id} data-testid={`audit-event-${event.type}`}>
          {event.details.friendlyName || event.details.message || ''}
        </div>
      ))}
    </div>
  ),
}))

vi.mock('@/services/feedbackService', () => ({
  submitFeedback: vi.fn(),
}))

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({
    user: { email: 'curator@example.org' },
  }),
}))

const mockFetch = vi.fn()
global.fetch = mockFetch

class MockEventSource {
  static instances: MockEventSource[] = []

  onmessage: ((event: MessageEvent<string>) => void) | null = null
  onerror: (() => void) | null = null
  close = vi.fn()

  constructor(public readonly url: string) {
    MockEventSource.instances.push(this)
  }

  emit(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent<string>)
  }
}

vi.stubGlobal('EventSource', MockEventSource)

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      'Content-Type': 'application/json',
    },
  })
}

function makeViewerFile(
  documentId: string,
  fileId: string,
  role: 'main' | 'supplement',
  displayName: string,
  tabOrder: number,
  status: 'ready' | 'pending' | 'failed' = 'ready',
) {
  const isReady = status === 'ready'
  return {
    file_id: fileId,
    role,
    display_name: displayName,
    display_mode: 'local_pdf' as const,
    status,
    tab_order: tabOrder,
    page_count: isReady ? 4 : null,
    content_url: isReady ? `/api/pdf-viewer/documents/${documentId}/files/${fileId}/content` : null,
    download_url: isReady ? `/api/weaviate/documents/${documentId}/files/${fileId}/download` : null,
    text_url: null,
  }
}

function defaultViewerFilesResponse(documentId: string) {
  return jsonResponse({
    document_id: documentId,
    files: [
      makeViewerFile(documentId, `${documentId}-main`, 'main', 'Main_Paper.pdf', 0),
    ],
  })
}

function renderPage(
  selectedDocuments: Array<{ id: string; title: string }> = [{ id: 'doc-1', title: 'Alpha paper' }],
) {
  return render(
    <MemoryRouter
      initialEntries={[
        {
          pathname: '/batch',
          state: {
            selectedDocumentIds: selectedDocuments.map((doc) => doc.id),
            selectedDocuments,
          },
        },
      ]}
    >
      <BatchPage />
    </MemoryRouter>,
  )
}

const liveBatch = {
  id: 'batch-live', flow_id: 'flow-1', flow_name: 'Evidence Flow', status: 'running',
  total_documents: 1, completed_documents: 0, failed_documents: 0, skipped_documents: 0,
  review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
  created_at: '2026-04-03T00:00:00Z',
}
const liveDocument = {
  type: 'DOCUMENT_STATUS', batch_id: liveBatch.id, batch_document_id: 'batch-doc-1',
  document_id: 'doc-1', position: 0, status: 'processing', result_files: [],
}

async function renderRunningBatch() {
  mockFetch.mockImplementation(async (url: string) => {
    if (url.startsWith('/api/flows?')) {
      return jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE })
    }
    if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
      const docId = url.split('/')[4]
      return defaultViewerFilesResponse(docId)
    }
    if (url === '/api/batches') return jsonResponse({ batches: [] })
    if (url === '/api/batches?status=active') return jsonResponse({ batches: [liveBatch] })
    if (url === '/api/batches/batch-live') return jsonResponse({
      ...liveBatch,
      documents: [{
        id: 'batch-doc-1', document_id: 'doc-1', document_title: 'Alpha paper',
        position: 0, status: 'pending', result_files: [],
      }],
    })
    throw new Error(`Unexpected fetch: ${url}`)
  })
  const page = renderPage()
  // Flush the resolved discovery/detail requests and the subscription effect.
  await act(async () => {})
  expect(MockEventSource.instances).toHaveLength(1)
  return page
}

describe('BatchPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    MockEventSource.instances = []
    openCurationWorkspaceMock.mockResolvedValue('review-gene')

    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url

      if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
        return Promise.resolve(
          jsonResponse({
            flows: [
              {
                id: 'flow-1',
                user_id: 7,
                name: 'Evidence Flow',
                description: 'Collects structured evidence',
                step_count: 2,
                execution_count: 3,
                last_executed_at: '2026-04-03T00:00:00Z',
                created_at: '2026-04-02T00:00:00Z',
                updated_at: '2026-04-03T00:00:00Z',
              },
            ],
            total: 1,
            page: 1,
            page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }),
        )
      }

      if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
        const docId = url.split('/')[4]
        return Promise.resolve(defaultViewerFilesResponse(docId))
      }

      if ((url === '/api/batches' || url === '/api/batches?status=active')) {
        return Promise.resolve(
          jsonResponse({
            batches: [],
          }),
        )
      }

      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })
  })

  it('rejects document status events without a canonical result manifest', () => {
    expect(() => requireBatchResultFiles(undefined, 'doc-1')).toThrow(
      'DOCUMENT_STATUS event for doc-1 omitted or corrupted the canonical result_files manifest',
    )
    expect(() => requireBatchResultFiles([{}], 'doc-1')).toThrow('corrupted')
    expect(requireBatchResultFiles([], 'doc-1')).toEqual([])
  })

  it.each([
    {
      label: 'event type',
      payload: {},
      message: 'Batch stream event omitted or corrupted the canonical type field',
    },
    {
      label: 'document result manifest',
      payload: {
        type: 'DOCUMENT_STATUS',
        batch_id: 'batch-live',
        document_id: 'doc-1',
        batch_document_id: 'batch-doc-1',
        position: 0,
        status: 'completed',
      },
      message: 'DOCUMENT_STATUS event for doc-1 omitted or corrupted the canonical result_files manifest',
    },
    {
      label: 'batch progress counter',
      payload: {
        type: 'BATCH_STATUS',
        batch_id: 'batch-live',
        failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
      },
      message: 'BATCH_STATUS event omitted or corrupted the canonical completed_documents field',
    },
    {
      label: 'skipped document counter',
      payload: { ...liveBatch, type: 'BATCH_STATUS', skipped_documents: null },
      message: 'BATCH_STATUS event omitted or corrupted the canonical skipped_documents field',
    },
    {
      label: 'interrupted document counter',
      payload: { ...liveBatch, type: 'BATCH_STATUS', interrupted_documents: null },
      message: 'BATCH_STATUS event omitted or corrupted the canonical interrupted_documents field',
    },
    {
      label: 'batch completion status',
      payload: {
        type: 'BATCH_COMPLETE',
        batch_id: 'batch-live',
        status: 'finished',
        total_documents: 1,
        completed_documents: 1,
        failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
        partial_documents: 0,
      },
      message: 'BATCH_COMPLETE event omitted or corrupted the canonical status field',
    },
  ])('surfaces a malformed $label from the live batch stream', async ({ payload, message }) => {
    await renderRunningBatch()
    const stream = MockEventSource.instances[0]
    stream.emit(payload)

    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(stream.close).not.toHaveBeenCalled()
    act(() => stream.emit(liveDocument))
    expect(await screen.findByText('Processing...')).toBeInTheDocument()
  })

  describe('stream recovery', () => {
    const auditKey = buildBatchAuditStorageKey(liveBatch.id)
    beforeEach(() => {
      localStorage.removeItem(auditKey)
      vi.stubEnv('VITE_BATCH_STREAM_RECONNECT_INITIAL_MS', '10')
      vi.stubEnv('VITE_BATCH_STREAM_RECONNECT_MAX_MS', '20')
    })
    afterEach(() => {
      vi.useRealTimers()
      vi.unstubAllEnvs()
      localStorage.removeItem(auditKey)
    })

    it('recovers the current snapshot after a drop and continues through completion', async () => {
      await renderRunningBatch()
      vi.useFakeTimers()
      const first = MockEventSource.instances[0]
      act(() => first.emit(liveDocument))
      const stored = localStorage.getItem(auditKey)
      expect(JSON.parse(stored!)).toHaveLength(1)
      act(() => first.onerror?.())
      act(() => vi.advanceTimersByTime(10))
      expect(MockEventSource.instances).toHaveLength(2)
      const second = MockEventSource.instances[1]
      expect(second.url).toBe(first.url)

      act(() => second.emit(liveDocument))
      expect(localStorage.getItem(auditKey)).toBe(stored)
      act(() => {
        second.emit({ ...liveDocument, status: 'completed', processing_time_ms: 250 })
        second.emit({ ...liveBatch, type: 'BATCH_STATUS', completed_documents: 1 })
      })
      expect(screen.getByText('250ms')).toBeInTheDocument()
      expect(screen.getByText('1 / 1')).toBeInTheDocument()
      // The batch finishes during a second outage. Its initial snapshot repeats
      // the completed row before delivering the terminal event.
      act(() => second.emit({ type: 'ERROR', message: 'Batch stream encountered an internal error' }))
      const beforeCompletion = localStorage.getItem(auditKey)
      act(() => second.onerror?.())
      act(() => vi.advanceTimersByTime(10))
      const third = MockEventSource.instances[2]
      act(() => {
        third.emit({ ...liveBatch, type: 'BATCH_STATUS', completed_documents: 1 })
        third.emit({ ...liveDocument, status: 'completed', processing_time_ms: 250 })
      })
      expect(localStorage.getItem(auditKey)).toBe(beforeCompletion)
      act(() => third.emit({
        ...liveBatch, type: 'BATCH_COMPLETE', status: 'completed', completed_documents: 1, partial_documents: 0,
      }))
      expect(screen.getByText('Completed · 1 / 1 succeeded')).toBeInTheDocument()
      expect(JSON.parse(localStorage.getItem(auditKey)!)).toMatchObject([
        { type: 'TOOL_START' }, { type: 'TOOL_COMPLETE' },
        { type: 'SUPERVISOR_ERROR' }, { type: 'SUPERVISOR_COMPLETE' },
      ])
      expect(third.close).toHaveBeenCalled()
      act(() => {
        third.onerror?.()
        vi.advanceTimersByTime(100)
      })
      expect(MockEventSource.instances).toHaveLength(3)
    })

    it('reports invalid JSON, accepts the next message and closes an open stream on unmount', async () => {
      const page = await renderRunningBatch()
      const stream = MockEventSource.instances[0]
      act(() => stream.onmessage?.(new MessageEvent('message', { data: '{' })))
      expect(screen.getByRole('alert')).toBeInTheDocument()
      expect(JSON.parse(localStorage.getItem(auditKey)!)).toMatchObject([{ type: 'SUPERVISOR_ERROR' }])
      act(() => stream.emit(liveDocument))
      expect(screen.getByText('Processing...')).toBeInTheDocument()
      page.unmount()
      expect(stream.close).toHaveBeenCalled()
    })

    it.each([
      { label: 'null branch', branches: [null] },
      { label: 'non-list manifest', branches: {} },
      { label: 'invalid branch output', branches: [{
        source_node_id: 'extract', output_node_id: 'format', status: 'completed', output: { type: [] },
      }] },
    ])('keeps the last valid document after a $label and accepts later progress', async ({ branches }) => {
      await renderRunningBatch()
      const stream = MockEventSource.instances[0]
      act(() => stream.emit(liveDocument))
      act(() => stream.emit({ ...liveDocument, status: 'completed', output_branches: branches }))

      expect(screen.getByText('Processing...')).toBeInTheDocument()
      expect(screen.getByRole('alert')).toHaveTextContent('output_branches')
      expect(JSON.parse(localStorage.getItem(auditKey)!)).toMatchObject([
        { type: 'TOOL_START' }, { type: 'SUPERVISOR_ERROR' },
      ])
      act(() => {
        stream.emit({ ...liveDocument, status: 'completed', output_branches: [], processing_time_ms: 250 })
        stream.emit({ ...liveBatch, type: 'BATCH_STATUS', completed_documents: 1 })
      })
      expect(screen.getByText('250ms')).toBeInTheDocument()
      expect(screen.getByText('1 / 1')).toBeInTheDocument()
      act(() => stream.emit({
        ...liveBatch, type: 'BATCH_COMPLETE', status: 'completed', completed_documents: 1, partial_documents: 0,
      }))
      expect(screen.getByText('Completed · 1 / 1 succeeded')).toBeInTheDocument()
    })

    it('backs off after repeated snapshot errors and resets after a valid progress snapshot', async () => {
      await renderRunningBatch()
      vi.useFakeTimers()
      for (const [index, delay] of [10, 20, 20].entries()) {
        const stream = MockEventSource.instances[index]
        act(() => {
          stream.emit({ type: 'ERROR', message: 'Batch stream encountered an internal error' })
          stream.onerror?.()
          vi.advanceTimersByTime(delay - 1)
        })
        expect(MockEventSource.instances).toHaveLength(index + 1)
        act(() => vi.advanceTimersByTime(1))
        expect(MockEventSource.instances).toHaveLength(index + 2)
      }
      const recovered = MockEventSource.instances[3]
      act(() => {
        recovered.emit({ ...liveBatch, type: 'BATCH_STATUS' })
        recovered.onerror?.()
        vi.advanceTimersByTime(10)
      })
      expect(MockEventSource.instances).toHaveLength(5)
    })

    it('caps repeated reconnect delays and cancels a pending retry on unmount', async () => {
      const page = await renderRunningBatch()
      vi.useFakeTimers()
      for (const [index, delay] of [10, 20, 20].entries()) {
        act(() => MockEventSource.instances[index].onerror?.())
        act(() => vi.advanceTimersByTime(delay - 1))
        expect(MockEventSource.instances).toHaveLength(index + 1)
        act(() => vi.advanceTimersByTime(1))
        expect(MockEventSource.instances).toHaveLength(index + 2)
      }
      act(() => MockEventSource.instances[3].onerror?.())
      page.unmount()
      act(() => vi.advanceTimersByTime(100))
      expect(MockEventSource.instances).toHaveLength(4)
    })
  })

  it('requests flows through the shared page-size contract', async () => {
    renderPage()

    await waitFor(() => {
      expect(mockFetch).toHaveBeenCalledWith(`/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`, {
        credentials: 'include',
      })
    })
  })

  it('preserves authoritative handoff identities in the batch detail mapping', () => {
    const extractionResultRefs = [
      {
        result_ref: 'extraction-result:extract-gene',
        extraction_result_id: 'extract-gene',
        adapter_key: 'gene',
      },
    ]

    expect(mapBatchDocument({
      id: 'batch-doc-1',
      document_id: 'doc-1',
      document_title: 'Alpha paper',
      position: 0,
      status: 'completed',
      result_files: [],
      review_session_ids: ['review-gene'],
      adapter_keys: ['gene'],
      extraction_result_ids: ['extract-gene'],
      extraction_result_refs: extractionResultRefs,
      flow_run_id: 'flow-run-1',
      origin_session_id: 'origin-1',
    })).toEqual(expect.objectContaining({
      review_session_ids: ['review-gene'],
      adapter_keys: ['gene'],
      extraction_result_ids: ['extract-gene'],
      extraction_result_refs: extractionResultRefs,
      flow_run_id: 'flow-run-1',
      origin_session_id: 'origin-1',
    }))
  })

  it('maps absent or null review-session IDs to authoritative zero', () => {
    expect(mapBatchDocument({
      id: 'batch-doc-zero',
      document_id: 'doc-zero',
      position: 0,
      status: 'completed',
      result_files: [],
      review_session_ids: null,
    }).review_session_ids).toEqual([])

    expect(mapBatchDocument({
      id: 'batch-doc-missing-ids',
      document_id: 'doc-missing-ids',
      position: 1,
      status: 'completed',
      result_files: [],
    }).review_session_ids).toEqual([])
  })

  it('hydrates a completed row from the live snapshot and opens its exact review session', async () => {
    await renderRunningBatch()
    MockEventSource.instances[0].emit({
      type: 'DOCUMENT_STATUS',
      batch_id: 'batch-live',
      document_id: 'doc-1',
      batch_document_id: 'batch-doc-1',
      position: 0,
      status: 'completed',
      result_files: [],
      review_session_ids: ['review-gene'],
      adapter_keys: ['gene'],
      extraction_result_ids: ['extract-gene'],
      extraction_result_refs: [{
        result_ref: 'extraction-result:extract-gene',
        extraction_result_id: 'extract-gene',
        adapter_key: 'gene',
      }],
      flow_run_id: 'flow-run-1',
      origin_session_id: 'origin-1',
      processing_time_ms: 1200,
    })

    fireEvent.click(await screen.findByRole('button', { name: 'Open in Review & Curate →' }))
    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(expect.objectContaining({
        sessionId: 'review-gene',
        documentId: 'doc-1',
        flowRunId: 'flow-run-1',
        queueFlowRunId: 'batch-live',
        originSessionId: 'origin-1',
      }))
    })
  })

  it('surfaces shared flow load errors in the setup panel', async () => {
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url

      if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
        return Promise.resolve(new Response(null, { status: 401 }))
      }

      if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
        const docId = url.split('/')[4]
        return Promise.resolve(defaultViewerFilesResponse(docId))
      }

      if ((url === '/api/batches' || url === '/api/batches?status=active')) {
        return Promise.resolve(
          jsonResponse({
            batches: [],
          }),
        )
      }

      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    renderPage()

    expect(await screen.findByText('Please log in to view your flows')).toBeInTheDocument()
  })

  it.each(['history', 'live'] as const)('shows explicit empty extraction outcomes from %s without a ZIP download', async (mode) => {
    const outputs = [{
      source_node_id: 'extract', output_node_id: 'format', status: 'completed',
      output: { type: 'CHAT_OUTPUT_READY', formatter_node_id: 'format', extraction_outcome: 'no_results' },
    }]
    const status = mode === 'live' ? 'running' : 'completed'
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.startsWith('/api/flows?')) {
        return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
      }
      if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
        const docId = url.split('/')[4]
        return Promise.resolve(defaultViewerFilesResponse(docId))
      }
      if ((url === '/api/batches' || url === '/api/batches?status=active')) {
        return Promise.resolve(jsonResponse({ batches: [{
          id: 'batch-empty', flow_id: 'flow-1', flow_name: 'Empty extraction flow', status,
          total_documents: 1, completed_documents: mode === 'history' ? 1 : 0,
          failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0, created_at: '2026-04-03T00:00:00Z',
        }] }))
      }
      if (url === '/api/batches/batch-empty') {
        return Promise.resolve(jsonResponse({
          id: 'batch-empty', flow_id: 'flow-1', status, total_documents: 1,
          completed_documents: mode === 'history' ? 1 : 0, failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
          documents: [{
            id: 'batch-doc-1', document_id: 'doc-1', document_title: 'Source document', position: 0,
            status: mode === 'history' ? 'completed' : 'pending', result_files: [],
            output_status: mode === 'history' ? 'complete' : undefined,
            output_branches: mode === 'history' ? outputs : [],
          }],
        }))
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })
    renderPage()
    if (mode === 'history') {
      fireEvent.click(await screen.findByText('Empty extraction flow'))
    } else {
      await waitFor(() => expect(MockEventSource.instances).toHaveLength(1))
      MockEventSource.instances[0].emit({
        type: 'DOCUMENT_STATUS', batch_id: 'batch-empty', document_id: 'doc-1', batch_document_id: 'batch-doc-1',
        position: 0, status: 'completed', result_files: [], output_status: 'complete', output_branches: outputs,
      })
      MockEventSource.instances[0].emit({
        type: 'BATCH_COMPLETE', status: 'completed', completed_documents: 1,
        failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0, partial_documents: 0, total_documents: 1,
      })
    }
    expect(await screen.findByText(/An extraction finished with zero objects/)).toHaveTextContent(
      'This does not establish that the source has no relevant findings.'
    )
    expect(screen.getByRole('button', { name: 'Download ZIP' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: /Download .*\.(csv|tsv|json)/ })).not.toBeInTheDocument()
  })

  it.each([
    ['review_pending', 'Awaiting review', 'awaiting review'],
    ['review_exhausted', 'Review limit reached', 'review limits reached'],
    ['interrupted', 'Interrupted', 'interrupted'],
  ] as const)('retains %s outcomes without claiming an export', async (status, label, counter) => {
    const counts = {
      completed_documents: 0, failed_documents: 0, skipped_documents: 0,
      review_pending_documents: Number(status === 'review_pending'),
      review_exhausted_documents: Number(status === 'review_exhausted'),
      interrupted_documents: Number(status === 'interrupted'),
    }
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.startsWith('/api/flows?')) return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
      if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
        const docId = url.split('/')[4]
        return Promise.resolve(defaultViewerFilesResponse(docId))
      }
      const batch = { id: 'batch-review', flow_id: 'flow-1', flow_name: 'Review flow', status: 'completed', total_documents: 1, ...counts, created_at: '2026-04-03T00:00:00Z' }
      if (url === '/api/batches' || url === '/api/batches?status=active') return Promise.resolve(jsonResponse({ batches: [batch] }))
      if (url === '/api/batches/batch-review') return Promise.resolve(jsonResponse({ ...batch, documents: [{
        id: 'batch-doc-1', document_id: 'doc-1', document_title: 'Saved source', position: 0,
        status, result_files: [], output_branches: [], review_details: { episode_id: 'retained-episode' },
      }] }))
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })
    renderPage()
    fireEvent.click(await screen.findByText('Review flow'))
    expect(await screen.findByText(`${label} — saved results retained`)).toBeInTheDocument()
    expect(screen.getByText(`1 ${counter}`)).toBeInTheDocument()
    expect(screen.getByText('0 successful')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download ZIP' })).toBeDisabled()
  })

  it('opens completed document feedback modeless with the active batch session and trace id', async () => {
    vi.mocked(submitFeedback).mockResolvedValue({
      status: 'success',
      feedback_id: 'feedback-1',
      message: 'Feedback submitted.',
    })
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url

      if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
        return Promise.resolve(
          jsonResponse({
            flows: [
              {
                id: 'flow-1',
                user_id: 7,
                name: 'Evidence Flow',
                description: 'Collects structured evidence',
                step_count: 2,
                execution_count: 3,
                last_executed_at: '2026-04-03T00:00:00Z',
                created_at: '2026-04-02T00:00:00Z',
                updated_at: '2026-04-03T00:00:00Z',
              },
            ],
            total: 1,
            page: 1,
            page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }),
        )
      }

      if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
        const docId = url.split('/')[4]
        return Promise.resolve(defaultViewerFilesResponse(docId))
      }

      if ((url === '/api/batches' || url === '/api/batches?status=active')) {
        return Promise.resolve(
          jsonResponse({
            batches: [
              {
                id: 'batch-1',
                flow_id: 'flow-1',
                flow_name: 'Evidence Flow',
                status: 'completed',
                total_documents: 1,
                completed_documents: 1,
                failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
                created_at: '2026-04-03T00:00:00Z',
              },
            ],
          }),
        )
      }

      if (url === '/api/batches/batch-1') {
        return Promise.resolve(
          jsonResponse({
            id: 'batch-1',
            flow_id: 'flow-1',
            status: 'completed',
            total_documents: 1,
            completed_documents: 1,
            failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
            documents: [
              {
                id: 'batch-doc-1',
                document_id: 'doc-1',
                document_title: 'Alpha paper',
                position: 1,
                status: 'completed',
                result_files: [
                  {
                    file_id: 'file-csv',
                    filename: 'alleles.csv',
                    format: 'csv',
                    download_url: '/api/files/file-csv/download',
                  },
                  {
                    file_id: 'file-json',
                    filename: 'genes.json',
                    format: 'json',
                    download_url: '/api/files/file-json/download',
                  },
                ],
                output_status: 'partial',
                processing_time_ms: 42,
                trace_id: 'trace-batch-doc-1',
              },
            ],
          }),
        )
      }

      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    renderPage()

    const evidenceFlowLabels = await screen.findAllByText('Evidence Flow')
    fireEvent.click(evidenceFlowLabels[evidenceFlowLabels.length - 1])
    await screen.findByText('Completed · 1 / 1 succeeded')
    expect(screen.getByText('Partial output · alleles.csv · genes.json')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download alleles.csv' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download genes.json' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'document actions' }))
    fireEvent.click(await screen.findByText('Provide Feedback'))

    const dialog = screen.getByRole('dialog', { name: 'Provide Feedback' })
    expect(dialog).toHaveAttribute('aria-modal', 'false')
    await waitFor(() => {
      expect(document.querySelector('.MuiBackdrop-root')).not.toBeInTheDocument()
    })

    fireEvent.change(screen.getByPlaceholderText(/enter your detailed feedback here/i), {
      target: { value: 'Batch document trace feedback' },
    })
    fireEvent.click(screen.getByText('Completed · 1 / 1 succeeded'))

    expect(screen.getByPlaceholderText(/enter your detailed feedback here/i)).toHaveValue(
      'Batch document trace feedback'
    )

    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => {
      expect(submitFeedback).toHaveBeenCalledWith({
        session_id: 'batch-1',
        curator_id: 'curator@example.org',
        feedback_text: 'Batch document trace feedback',
        trace_ids: ['trace-batch-doc-1'],
      })
    })
  })
  describe('records set aside by the review (ALL-1561)', () => {
    const setAside = (count: number, leftOut: number, included: number) => ({
      count,
      results: [{ extraction_result_id: 'result-1', node_id: 'extract', episode_id: 'ep-1', count }],
      outputs: [{
        type: 'FILE_READY', formatter_node_id: 'tsv-out', file_id: 'file-1', filename: 'reagents.tsv',
        included, left_out: leftOut,
      }],
      left_out_of_outputs: leftOut,
      included_in_outputs: included,
    })
    const resultFile = (id: string) => ({ file_id: id, filename: `${id}.tsv`, download_url: `/api/files/${id}/download` })
    let heldDocumentIds: string[] = []
    beforeEach(() => {
      heldDocumentIds = []
    })
    const viewerResponse = (documentId: string, label: string) => heldDocumentIds.includes(documentId) ? ({
      flow_run_id: 'batch-set-aside',
      document_id: documentId,
      set_aside_count: 0,
      results: [{
        extraction_result_id: `result-${documentId}`, node_id: 'extract', step: 1, agent_name: 'Reagent extractor',
        review_fields_available: true, held_by_curator: true, records: [],
      }],
    }) : ({
      flow_run_id: 'batch-set-aside',
      document_id: documentId,
      set_aside_count: 1,
      results: [{
        extraction_result_id: `result-${documentId}`, node_id: 'extract', step: 1, agent_name: 'Reagent extractor',
        review_fields_available: true, held_by_curator: false,
        records: [{
          extraction_result_id: `result-${documentId}`, label, review_status: 'set aside',
          review_reason: 'Named only in the acknowledgements.',
          fields: [{ field_ref: 'object.pack.Reagent.name', label: 'Name', value: label }],
        }],
      }],
    })

    function mockSetAsideBatch() {
      const batch = {
        id: 'batch-set-aside', flow_id: 'flow-1', flow_name: 'Reagent table', status: 'completed',
        total_documents: 3, completed_documents: 3, failed_documents: 0, skipped_documents: 0,
        review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
        created_at: '2026-11-19T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [batch] }))
        }
        if (url === '/api/batches/batch-set-aside') {
          return Promise.resolve(jsonResponse({ ...batch, documents: [
            {
              id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0, status: 'completed',
              result_files: [resultFile('alpha')], review_details: { set_aside: setAside(1, 1, 0) },
            },
            {
              id: 'bd-2', document_id: 'doc-2', document_title: 'Beta paper', position: 1, status: 'completed',
              result_files: [resultFile('beta')], review_details: { set_aside: setAside(2, 0, 2) },
            },
            {
              id: 'bd-3', document_id: 'doc-3', document_title: 'Gamma paper', position: 2, status: 'completed',
              result_files: [resultFile('gamma')], review_details: null,
            },
          ] }))
        }
        if (url.startsWith('/api/curation-workspace/flow-runs/batch-set-aside/set-aside-records?document_id=doc-1')) {
          return Promise.resolve(jsonResponse(viewerResponse('doc-1', 'anti-plim')))
        }
        if (url.startsWith('/api/curation-workspace/flow-runs/batch-set-aside/set-aside-records?document_id=doc-2')) {
          return Promise.resolve(jsonResponse(viewerResponse('doc-2', 'UAS-frzw')))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })
    }

    it('keeps set-aside papers finished and labels records left out, included or absent', async () => {
      mockSetAsideBatch()
      renderPage()
      fireEvent.click(await screen.findByText('Reagent table'))
      await screen.findByText('Completed · 3 / 3 succeeded')

      expect(screen.getByText('3 successful')).toBeInTheDocument()
      expect(screen.getByText('Finished, 1 record set aside, not in the file')).toBeInTheDocument()
      const leftOutButton = screen.getByRole('button', { name: 'View set-aside record for Alpha paper' })
      expect(leftOutButton).toHaveTextContent('View set-aside record')
      expect(screen.getByText('Finished, 2 records set aside by review')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'View set-aside records for Beta paper' })).toHaveTextContent(/^View$/)
      expect(screen.queryByRole('button', { name: /for Gamma paper/ })).not.toBeInTheDocument()
      expect(screen.getByText('gamma.tsv')).toBeInTheDocument()
      // Finished papers keep their downloads and are not reported as awaiting review.
      expect(screen.getByRole('button', { name: 'Download alpha.tsv' })).toBeInTheDocument()
      expect(screen.queryByText(/Awaiting review/)).not.toBeInTheDocument()

      fireEvent.click(leftOutButton)
      const dialog = await screen.findByRole('dialog', { name: '1 record set aside' })
      expect(await within(dialog).findByText('anti-plim', { selector: 'span' })).toBeInTheDocument()
      expect(within(dialog).getByText('Not in the file')).toBeInTheDocument()
    })

    it('shows a header count and one combined viewer for all set-aside papers', async () => {
      mockSetAsideBatch()
      renderPage()
      fireEvent.click(await screen.findByText('Reagent table'))
      await screen.findByText('Completed · 3 / 3 succeeded')

      expect(screen.getByText('3 records set aside in 2 papers.')).toBeInTheDocument()
      expect(screen.getByText(/Some are not in the files\./)).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '3 records set aside' }))

      const dialog = await screen.findByRole('dialog', { name: '3 records set aside in 2 papers' })
      expect(within(dialog).getByRole('button', { name: /Alpha paper/ })).toHaveAttribute('aria-expanded', 'true')
      expect(within(dialog).getByRole('button', { name: /Beta paper/ })).toHaveAttribute('aria-expanded', 'false')
      expect(await within(dialog).findByText('anti-plim', { selector: 'span' })).toBeInTheDocument()
      fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    })

    it('keeps the paper counts and explains a paper whose records a curator is deciding', async () => {
      heldDocumentIds = ['doc-1']
      mockSetAsideBatch()
      renderPage()
      fireEvent.click(await screen.findByText('Reagent table'))
      await screen.findByText('Completed · 3 / 3 succeeded')

      // The run set the record aside; the label and chip keep that count while a curator decides it.
      expect(screen.getByText('Finished, 1 record set aside, not in the file')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '3 records set aside' })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'View set-aside record for Alpha paper' }))
      const dialog = await screen.findByRole('dialog', { name: '1 record set aside' })
      expect(await within(dialog).findByText(
        'A curator is deciding these records in Review & Curate. They are not listed here until that is finished.',
      )).toBeInTheDocument()
      expect(within(dialog).queryByText(/0 record/)).not.toBeInTheDocument()
    })

    it('writes an audit line when a live paper finishes with records set aside', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        const batch = {
          id: 'batch-live', flow_id: 'flow-1', flow_name: 'Reagent table', status: 'running', total_documents: 1,
          completed_documents: 0, failed_documents: 0, skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0,
          interrupted_documents: 0, created_at: '2026-11-19T00:00:00Z',
        }
        if (url === '/api/batches') return Promise.resolve(jsonResponse({ batches: [] }))
        if (url === '/api/batches?status=active') return Promise.resolve(jsonResponse({ batches: [batch] }))
        if (url === '/api/batches/batch-live') {
          return Promise.resolve(jsonResponse({ ...batch, documents: [{
            id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0, status: 'pending', result_files: [],
          }] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })
      renderPage()
      await waitFor(() => expect(MockEventSource.instances).toHaveLength(1))
      const stream = MockEventSource.instances[0]
      act(() => {
        stream.emit({
          type: 'DOCUMENT_STATUS', batch_id: 'batch-live', document_id: 'doc-1', batch_document_id: 'bd-1',
          position: 0, status: 'completed', result_files: [resultFile('alpha')],
          review_details: { set_aside: setAside(1, 1, 0) },
        })
      })
      expect(await screen.findByTestId('audit-warning'))
        .toHaveTextContent('Alpha paper: 1 record set aside by review, not in the file')

      act(() => {
        stream.emit({
          type: 'BATCH_COMPLETE', status: 'completed', completed_documents: 1, failed_documents: 0,
          skipped_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
          partial_documents: 0, total_documents: 1,
        })
      })

      expect(await screen.findByText('Finished, 1 record set aside, not in the file')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '1 record set aside' })).toBeInTheDocument()
      expect(screen.queryByText(/set aside in \d+ papers/)).not.toBeInTheDocument()

      // Completed collapses the drawer by default; 1-click Audit Log re-opens it with the warning intact.
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: /Audit Log/ }))
      expect(screen.getByTestId('audit-warning'))
        .toHaveTextContent('Alpha paper: 1 record set aside by review, not in the file')
    })

    it('reads a set-aside summary only for completed papers and rejects a corrupted one', () => {
      expect(readBatchSetAside('review_pending', { episode_id: 'retained' }, 'doc-1')).toBeNull()
      expect(readBatchSetAside('completed', null, 'doc-1')).toBeNull()
      expect(readBatchSetAside('completed', { set_aside: setAside(1, 1, 0) }, 'doc-1')).toEqual(setAside(1, 1, 0))
      expect(() => readBatchSetAside('completed', { set_aside: { count: 'one' } }, 'doc-1'))
        .toThrow('Batch document doc-1 has a corrupted set-aside summary')
    })
  })

  describe('batch reading file selection and provenance (KANBAN-2133)', () => {
    function setupTwoPapersMock(options?: {
      doc1Files?: ReturnType<typeof makeViewerFile>[]
      doc2Files?: ReturnType<typeof makeViewerFile>[]
      doc1FetchError?: boolean
      doc1Deferred?: Promise<Response>
      onCreateBatch?: (body: unknown) => Response
    }) {
      const doc1Files = options?.doc1Files ?? [
        makeViewerFile('doc-1', 'f-doc1-main', 'main', 'Alpha_Main.pdf', 0),
        makeViewerFile('doc-1', 'f-doc1-s1', 'supplement', 'Table_S1.pdf', 1),
        makeViewerFile('doc-1', 'f-doc1-s2', 'supplement', 'Figure_S2.pdf', 2),
      ]
      const doc2Files = options?.doc2Files ?? [
        makeViewerFile('doc-2', 'f-doc2-main', 'main', 'Beta_Only.pdf', 0),
      ]

      let doc1FailedOnce = false

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Test flow',
              step_count: 2, execution_count: 1, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [] }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          const parsedBody = JSON.parse(String(init.body))
          if (options?.onCreateBatch) {
            return Promise.resolve(options.onCreateBatch(parsedBody))
          }
          return Promise.resolve(jsonResponse({
            id: 'batch-created-1',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'running',
            total_documents: 2,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 1,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            started_at: '2026-04-03T00:00:01Z',
            completed_at: null,
            documents: [
              {
                id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
                status: 'pending', selected_file_ids: ['f-doc1-s1', 'f-doc1-s2'], files_read: null, skip_reason: null, result_files: [],
              },
              {
                id: 'bd-2', document_id: 'doc-2', document_title: 'Beta paper', position: 1,
                status: 'skipped', selected_file_ids: [], files_read: null, skip_reason: 'No files selected', result_files: [],
              },
            ],
          }))
        }
        if ((url === '/api/batches' || url === '/api/batches?status=active') && init?.method !== 'POST') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/pdf-viewer/documents/doc-1/files') {
          if (options?.doc1Deferred) {
            return options.doc1Deferred
          }
          if (options?.doc1FetchError && !doc1FailedOnce) {
            doc1FailedOnce = true
            return Promise.resolve(new Response(null, { status: 500 }))
          }
          return Promise.resolve(jsonResponse({ document_id: 'doc-1', files: doc1Files }))
        }
        if (url === '/api/pdf-viewer/documents/doc-2/files') {
          return Promise.resolve(jsonResponse({ document_id: 'doc-2', files: doc2Files }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })
    }

    async function selectValidFlow() {
      const flowSelect = screen.getByRole('combobox')
      await waitFor(() => {
        expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true')
      })
      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Evidence Flow' }))
      await screen.findByText('PDF input · File output')
    }

    it('supports all 3 "Set for all papers" shortcuts, clears 1-file papers without main fallback under Supplements only, and posts exact documents payload', async () => {
      let submittedPayload: unknown = null
      setupTwoPapersMock({
        onCreateBatch: (body) => {
          submittedPayload = body
          return jsonResponse({
            id: 'batch-created-1',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'running',
            total_documents: 2,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 1,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            started_at: '2026-04-03T00:00:01Z',
            completed_at: null,
            documents: [
              {
                id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
                status: 'pending', selected_file_ids: ['f-doc1-s1', 'f-doc1-s2'], files_read: null, skip_reason: null, result_files: [],
              },
              {
                id: 'bd-2', document_id: 'doc-2', document_title: 'Beta paper', position: 1,
                status: 'skipped', selected_file_ids: [], files_read: null, skip_reason: 'No files selected', result_files: [],
              },
            ],
          })
        },
      })

      renderPage([
        { id: 'doc-1', title: 'Alpha paper' },
        { id: 'doc-2', title: 'Beta paper' },
      ])

      expect(screen.queryByText('Shortcuts tick the menus below.')).not.toBeInTheDocument()
      expect(await screen.findByRole('button', { name: 'Reading: All 3 files' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Reading: Main paper' })).toBeInTheDocument()
      expect(screen.getByText('Running 2 of 2')).toBeInTheDocument()

      await selectValidFlow()

      // Main only
      fireEvent.click(screen.getByRole('button', { name: 'Main only' }))
      expect(screen.getAllByRole('button', { name: 'Reading: Main paper' })).toHaveLength(2)
      expect(screen.getByText('Running 2 of 2')).toBeInTheDocument()

      // All files
      fireEvent.click(screen.getByRole('button', { name: 'All files' }))
      expect(screen.getByRole('button', { name: 'Reading: All 3 files' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Reading: Main paper' })).toBeInTheDocument()

      // Supplements: doc-1 keeps 2 supplements, doc-2 (1-file paper) clears to Nothing selected with zero fallback to Main paper
      fireEvent.click(screen.getByRole('button', { name: 'Supplements' }))
      expect(screen.getByRole('button', { name: 'Reading: 2 of 3 files' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Reading: Nothing selected' })).toBeInTheDocument()
      expect(screen.getByText('Will be skipped — no supplements')).toBeInTheDocument()
      expect(screen.getByText('Running 1 of 2 (1 skipped)')).toBeInTheDocument()

      const startButton = screen.getByRole('button', { name: 'Run batch' })
      expect(startButton).toBeEnabled()
      fireEvent.click(startButton)

      await waitFor(() => {
        expect(submittedPayload).toEqual({
          flow_id: 'flow-1',
          documents: [
            { document_id: 'doc-1', selected_file_ids: ['f-doc1-s1', 'f-doc1-s2'] },
            { document_id: 'doc-2', selected_file_ids: [] },
          ],
        })
      })

      // Skipped paper is immediately shown as Skipped in Running view
      expect(await screen.findByText('Skipped')).toBeInTheDocument()
      expect(screen.getByText('No files selected')).toBeInTheDocument()
    })

    it('shows "Will be skipped — no files selected" on manual clearing and disables Run batch when all papers are skipped', async () => {
      setupTwoPapersMock({
        doc1Files: [
          makeViewerFile('doc-1', 'f-doc1-main', 'main', 'Alpha_Main.pdf', 0),
          makeViewerFile('doc-1', 'f-doc1-s1', 'supplement', 'Table_S1.pdf', 1),
        ],
        doc2Files: [
          makeViewerFile('doc-2', 'f-doc2-main', 'main', 'Beta_Only.pdf', 0),
        ],
      })

      renderPage([
        { id: 'doc-1', title: 'Alpha paper' },
        { id: 'doc-2', title: 'Beta paper' },
      ])

      expect(await screen.findByRole('button', { name: 'Reading: Both files' })).toBeInTheDocument()
      await selectValidFlow()

      // Manually untick both files on doc-1
      fireEvent.click(screen.getByRole('button', { name: 'Reading: Both files' }))
      fireEvent.click(screen.getByRole('menuitem', { name: /Alpha_Main\.pdf/ }))
      fireEvent.click(screen.getByRole('menuitem', { name: /Table_S1\.pdf/ }))
      fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

      expect(screen.getByRole('button', { name: 'Reading: Nothing selected' })).toBeInTheDocument()
      expect(screen.getByText('Will be skipped — no files selected')).toBeInTheDocument()
      expect(screen.getByText('Running 1 of 2 (1 skipped)')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeEnabled()

      // Now also manually untick doc-2's only file so X === 0
      fireEvent.click(screen.getByRole('button', { name: 'Reading: Main paper' }))
      fireEvent.click(screen.getByRole('menuitem', { name: /Beta_Only\.pdf/ }))
      fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

      expect(screen.getAllByText('Will be skipped — no files selected')).toHaveLength(2)
      expect(screen.getByText('Running 0 of 2 (2 skipped)')).toBeInTheDocument()
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('All skipped')
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()
    })

    it('disables Run batch while files are loading and when a paper file fetch fails, and recovers on Retry', async () => {
      let resolveDoc1!: (response: Response) => void
      const doc1Deferred = new Promise<Response>((resolve) => {
        resolveDoc1 = resolve
      })

      setupTwoPapersMock({ doc1Deferred })
      const { unmount } = renderPage([
        { id: 'doc-1', title: 'Alpha paper' },
        { id: 'doc-2', title: 'Beta paper' },
      ])

      await selectValidFlow()
      expect(screen.getAllByText(/Loading files…/).length).toBeGreaterThanOrEqual(1)
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()

      act(() => {
        resolveDoc1(jsonResponse({
          document_id: 'doc-1',
          files: [makeViewerFile('doc-1', 'f-doc1-main', 'main', 'Alpha_Main.pdf', 0)],
        }))
      })

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Run batch' })).toBeEnabled()
      })
      unmount()

      // Now test error + Retry recovery
      setupTwoPapersMock({ doc1FetchError: true })
      renderPage([
        { id: 'doc-1', title: 'Alpha paper' },
        { id: 'doc-2', title: 'Beta paper' },
      ])

      await selectValidFlow()
      expect(await screen.findByText(/Failed to fetch the paper's files \(500\)/)).toBeInTheDocument()
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('File error')
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()

      fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Reading: All 3 files' })).toBeInTheDocument()
      })
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('Ready to run · 2 papers')
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeEnabled()
    })

    it('renders Skipped rows, Z skipped header chip, and expandable Read provenance from REST history including (removed) files', async () => {
      const batchSummary = {
        id: 'batch-prov-rest',
        flow_id: 'flow-1',
        flow_name: 'Provenance Flow',
        status: 'completed',
        total_documents: 3,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 1,
        review_pending_documents: 1,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-04-03T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [batchSummary] }))
        }
        if (url === '/api/batches/batch-prov-rest') {
          return Promise.resolve(jsonResponse({
            ...batchSummary,
            documents: [
              {
                id: 'bd-1',
                document_id: 'doc-1',
                document_title: 'Alpha paper',
                position: 0,
                status: 'completed',
                selected_file_ids: ['f-main', 'f-s1', 'f-s2'],
                files_read: [
                  { file_id: 'f-main', file_name: 'Alpha_Main.pdf', role: 'main', removed: false },
                  { file_id: 'f-s1', file_name: 'Table_S1.xlsx', role: 'supplement', removed: false },
                  { file_id: 'f-s2', file_name: 'Old_Supplement.pdf', role: 'supplement', removed: true },
                ],
                skip_reason: null,
                result_files: [
                  { file_id: 'rf-1', filename: 'alleles.csv', download_url: '/api/files/rf-1/download' },
                ],
              },
              {
                id: 'bd-2',
                document_id: 'doc-2',
                document_title: 'Beta paper',
                position: 1,
                status: 'review_pending',
                selected_file_ids: ['f-b-s1'],
                files_read: [
                  { file_id: 'f-b-s1', file_name: 'Beta_Supp.pdf', role: 'supplement', removed: false },
                ],
                skip_reason: null,
                result_files: [],
              },
              {
                id: 'bd-3',
                document_id: 'doc-3',
                document_title: 'Gamma paper',
                position: 2,
                status: 'skipped',
                selected_file_ids: [],
                files_read: null,
                skip_reason: 'No files selected',
                result_files: [],
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Provenance Flow'))
      await screen.findByText('Completed · 1 / 3 succeeded')

      // Completed summary metadata
      expect(screen.getByText('1 successful')).toBeInTheDocument()
      expect(screen.getByText('1 awaiting review')).toBeInTheDocument()
      expect(screen.getByText('1 skipped')).toBeInTheDocument()

      // Skipped row badge & reason
      expect(screen.getByText('Skipped')).toBeInTheDocument()
      expect(screen.getByText('No files selected')).toBeInTheDocument()

      // Expandable Read: summaries on completed & review-stopped rows
      const alphaReadToggle = screen.getByRole('button', { name: 'Read: Main paper + 2 supplements' })
      expect(alphaReadToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByText('Old_Supplement.pdf (removed)')).not.toBeInTheDocument()

      fireEvent.click(alphaReadToggle)
      expect(alphaReadToggle).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByText('Alpha_Main.pdf')).toBeInTheDocument()
      expect(screen.getByText('Table_S1.xlsx')).toBeInTheDocument()
      expect(screen.getByText('Old_Supplement.pdf (removed)')).toBeInTheDocument()

      const betaReadToggle = screen.getByRole('button', { name: 'Read: 1 supplement' })
      fireEvent.click(betaReadToggle)
      expect(screen.getByText('Beta_Supp.pdf')).toBeInTheDocument()
    })

    it('hydrates skipped rows, skipped counter, and files_read provenance from live SSE events', async () => {
      const runningBatch = {
        id: 'batch-sse-prov',
        flow_id: 'flow-1',
        flow_name: 'Live Provenance Flow',
        status: 'running',
        total_documents: 2,
        completed_documents: 0,
        failed_documents: 0,
        skipped_documents: 1,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-04-03T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches') return Promise.resolve(jsonResponse({ batches: [] }))
        if (url === '/api/batches?status=active') return Promise.resolve(jsonResponse({ batches: [runningBatch] }))
        if (url === '/api/batches/batch-sse-prov') {
          return Promise.resolve(jsonResponse({
            ...runningBatch,
            documents: [
              {
                id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
                status: 'pending', selected_file_ids: ['f-main'], files_read: null, skip_reason: null, result_files: [],
              },
              {
                id: 'bd-2', document_id: 'doc-2', document_title: 'Beta paper', position: 1,
                status: 'pending', selected_file_ids: [], files_read: null, skip_reason: null, result_files: [],
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      await waitFor(() => expect(MockEventSource.instances).toHaveLength(1))
      const stream = MockEventSource.instances[0]

      act(() => {
        stream.emit({
          type: 'BATCH_STATUS',
          batch_id: 'batch-sse-prov',
          status: 'running',
          total_documents: 2,
          completed_documents: 0,
          failed_documents: 0,
          skipped_documents: 1,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          document_provenance: {
            'doc-1': { status: 'processing', selected_file_ids: ['f-main'], files_read: null, skip_reason: null },
            'doc-2': { status: 'skipped', selected_file_ids: [], files_read: null, skip_reason: 'No files selected' },
          },
        })
      })

      expect(screen.getByText('1 / 2')).toBeInTheDocument()
      expect(screen.getByText('Skipped')).toBeInTheDocument()
      expect(screen.getByText('No files selected')).toBeInTheDocument()

      act(() => {
        stream.emit({
          type: 'DOCUMENT_STATUS',
          batch_id: 'batch-sse-prov',
          batch_document_id: 'bd-1',
          document_id: 'doc-1',
          position: 0,
          status: 'completed',
          selected_file_ids: ['f-main'],
          files_read: [
            { file_id: 'f-main', file_name: 'Alpha_Main.pdf', role: 'main', removed: false },
          ],
          skip_reason: null,
          result_files: [{ file_id: 'rf-1', filename: 'genes.tsv', download_url: '/api/files/rf-1/download' }],
          processing_time_ms: 300,
        })
        stream.emit({
          type: 'BATCH_COMPLETE',
          batch_id: 'batch-sse-prov',
          status: 'completed',
          total_documents: 2,
          completed_documents: 1,
          failed_documents: 0,
          skipped_documents: 1,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          partial_documents: 0,
          document_provenance: {
            'doc-1': {
              status: 'completed',
              selected_file_ids: ['f-main'],
              files_read: [
                { file_id: 'f-main', file_name: 'Alpha_Main.pdf', role: 'main', removed: false },
              ],
              skip_reason: null,
            },
            'doc-2': {
              status: 'skipped',
              selected_file_ids: [],
              files_read: null,
              skip_reason: 'No files selected',
            },
          },
        })
      })

      expect(await screen.findByText('Completed · 1 / 2 succeeded')).toBeInTheDocument()
      expect(screen.getByText('1 successful')).toBeInTheDocument()
      expect(screen.getByText('1 skipped')).toBeInTheDocument()
      expect(screen.getByText('Skipped')).toBeInTheDocument()

      const readToggle = screen.getByRole('button', { name: 'Read: Main paper' })
      fireEvent.click(readToggle)
      expect(screen.getByText('Alpha_Main.pdf')).toBeInTheDocument()
    })

    it('emits TOOL_COMPLETE (not DOMAIN_SKIPPED) for skipped SSE rows, respects explicit nulls vs omitted fields, and clears AuditPanel on Start New Batch', async () => {
      const batchId = 'batch-sse-audit-reset'
      const auditKey = buildBatchAuditStorageKey(batchId)
      localStorage.removeItem(auditKey)

      const runningBatch = {
        id: batchId,
        flow_id: 'flow-1',
        flow_name: 'Audit Reset Flow',
        status: 'running',
        total_documents: 2,
        completed_documents: 0,
        failed_documents: 0,
        skipped_documents: 1,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-04-03T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches') return Promise.resolve(jsonResponse({ batches: [] }))
        if (url === '/api/batches?status=active') return Promise.resolve(jsonResponse({ batches: [runningBatch] }))
        if (url === `/api/batches/${batchId}`) {
          return Promise.resolve(jsonResponse({
            ...runningBatch,
            documents: [
              {
                id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
                status: 'completed',
                selected_file_ids: ['f-main'],
                files_read: [{ file_id: 'f-main', file_name: 'Alpha_Main.pdf', role: 'main', removed: false }],
                skip_reason: null, result_files: [],
              },
              {
                id: 'bd-2', document_id: 'doc-2', document_title: 'Beta paper', position: 1,
                status: 'pending', selected_file_ids: [], files_read: null, skip_reason: null, result_files: [],
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      await waitFor(() => expect(MockEventSource.instances).toHaveLength(1))
      const stream = MockEventSource.instances[0]

      // 1) Skipped DOCUMENT_STATUS emits TOOL_COMPLETE (never DOMAIN_SKIPPED)
      act(() => {
        stream.emit({
          type: 'DOCUMENT_STATUS',
          batch_id: batchId,
          batch_document_id: 'bd-2',
          document_id: 'doc-2',
          position: 1,
          status: 'skipped',
          selected_file_ids: [],
          files_read: null,
          skip_reason: 'No files selected',
          result_files: [],
        })
      })

      expect(screen.queryByTestId('audit-event-DOMAIN_SKIPPED')).not.toBeInTheDocument()
      expect(screen.getByTestId('audit-event-TOOL_COMPLETE')).toHaveTextContent(
        'Skipped: Beta paper (No files selected)',
      )

      // 2) Omitted files_read in document_provenance preserves existing Read: summary,
      //    while an authoritative explicit null clears stale files_read.
      expect(screen.getByRole('button', { name: 'Read: Main paper' })).toBeInTheDocument()
      act(() => {
        stream.emit({
          type: 'BATCH_STATUS',
          batch_id: batchId,
          status: 'running',
          total_documents: 2,
          completed_documents: 1,
          failed_documents: 0,
          skipped_documents: 1,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          document_provenance: {
            'doc-1': { status: 'completed' },
          },
        })
      })
      expect(screen.getByRole('button', { name: 'Read: Main paper' })).toBeInTheDocument()

      act(() => {
        stream.emit({
          type: 'BATCH_COMPLETE',
          batch_id: batchId,
          status: 'completed',
          total_documents: 2,
          completed_documents: 1,
          failed_documents: 0,
          skipped_documents: 1,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          partial_documents: 0,
          document_provenance: {
            'doc-1': { status: 'completed', selected_file_ids: ['f-main'], files_read: null, skip_reason: null },
            'doc-2': { status: 'skipped', selected_file_ids: [], files_read: null, skip_reason: 'No files selected' },
          },
        })
      })
      expect(await screen.findByText('Completed · 1 / 2 succeeded')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Read: Main paper' })).not.toBeInTheDocument()

      // 3) New batch clears AuditPanel in memory while leaving persisted history intact
      const storedBeforeReset = localStorage.getItem(auditKey)
      expect(storedBeforeReset).toBeTruthy()
      expect(Number(screen.getByTestId('audit-log-count').textContent)).toBeGreaterThan(0)

      fireEvent.click(screen.getByRole('button', { name: 'New batch' }))
      expect(await screen.findByText('No papers selected')).toBeInTheDocument()
      expect(screen.getByTestId('audit-log-count')).toHaveTextContent('0')
      fireEvent.click(screen.getByRole('button', { name: /Audit Log/ }))
      expect(screen.getByTestId('audit-panel')).toHaveAttribute('data-event-count', '0')
      expect(localStorage.getItem(auditKey)).toBe(storedBeforeReset)
      localStorage.removeItem(auditKey)
    })

    it('locks Setup controls and Recent Batches while POST /api/batches is in flight and hydrates flow_id strictly from server response', async () => {
      let resolvePost!: (response: Response) => void
      const postPromise = new Promise<Response>((resolve) => {
        resolvePost = resolve
      })
      let recentBatchDetailFetched = false

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [
              {
                id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Flow 1',
                step_count: 2, execution_count: 1, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
              {
                id: 'flow-server', user_id: 7, name: 'Authoritative Server Flow', description: 'Flow 2',
                step_count: 2, execution_count: 1, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
            ],
            total: 2, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [] }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          return postPromise
        }
        if (url === '/api/batches') {
          return Promise.resolve(jsonResponse({
            batches: [{
              id: 'batch-history-1', flow_id: 'flow-1', flow_name: 'Old History Run', status: 'completed',
              total_documents: 1, completed_documents: 1, failed_documents: 0, skipped_documents: 0,
              review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
              created_at: '2026-04-01T00:00:00Z',
            }],
          }))
        }
        if (url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/batches/batch-history-1') {
          recentBatchDetailFetched = true
          return Promise.resolve(jsonResponse({ id: 'batch-history-1' }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])
      expect(await screen.findByRole('button', { name: 'Reading: Main paper' })).toBeInTheDocument()
      await selectValidFlow()

      fireEvent.click(screen.getByRole('button', { name: 'Run batch' }))

      // While POST /api/batches is in flight, Setup & History controls are locked
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'All files' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Main only' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Supplements' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Reading: Main paper' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Change papers' })).toBeDisabled()
      expect(screen.getByRole('combobox')).toHaveAttribute('aria-disabled', 'true')

      fireEvent.click(screen.getByText('Old History Run'))
      expect(recentBatchDetailFetched).toBe(false)

      // Complete POST with server-returned flow_id and terminal completed status
      act(() => {
        resolvePost(jsonResponse({
          id: 'batch-server-flow',
          flow_id: 'flow-server',
          flow_name: 'Authoritative Server Flow',
          status: 'completed',
          total_documents: 1,
          completed_documents: 1,
          failed_documents: 0,
          skipped_documents: 0,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          created_at: '2026-04-03T00:00:00Z',
          started_at: '2026-04-03T00:00:01Z',
          completed_at: '2026-04-03T00:00:02Z',
          documents: [{
            id: 'bd-1', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
            status: 'completed', selected_file_ids: ['doc-1-main'], files_read: null, skip_reason: null, result_files: [],
          }],
        }))
      })

      expect(await screen.findByText('Completed · 1 / 1 succeeded')).toBeInTheDocument()
      expect(screen.getByText('Flow: Authoritative Server Flow')).toBeInTheDocument()
    })

    it('invalidates an in-flight Recent Batch GET when Run batch begins so a stale response cannot overwrite the new batch', async () => {
      let resolveRecentBatch!: (response: Response) => void
      const recentBatchPromise = new Promise<Response>((resolve) => {
        resolveRecentBatch = resolve
      })

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Flow 1',
              step_count: 2, execution_count: 1, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [] }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          return Promise.resolve(jsonResponse({
            id: 'batch-fresh-run',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'running',
            total_documents: 1,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 0,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            started_at: '2026-04-03T00:00:01Z',
            completed_at: null,
            documents: [{
              id: 'bd-fresh', document_id: 'doc-1', document_title: 'Alpha paper', position: 0,
              status: 'pending', selected_file_ids: ['doc-1-main'], files_read: null, skip_reason: null, result_files: [],
            }],
          }))
        }
        if (url === '/api/batches') {
          return Promise.resolve(jsonResponse({
            batches: [{
              id: 'batch-stale-history', flow_id: 'flow-old', flow_name: 'Stale History Run', status: 'completed',
              total_documents: 1, completed_documents: 1, failed_documents: 0, skipped_documents: 0,
              review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
              created_at: '2026-04-01T00:00:00Z',
            }],
          }))
        }
        if (url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/batches/batch-stale-history') {
          return recentBatchPromise
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])
      expect(await screen.findByRole('button', { name: 'Reading: Main paper' })).toBeInTheDocument()
      await selectValidFlow()

      // Click a recent batch (leaves GET /api/batches/batch-stale-history in flight), then click Run batch
      fireEvent.click(await screen.findByText('Stale History Run'))
      fireEvent.click(screen.getByRole('button', { name: 'Run batch' }))

      expect(await screen.findByText('Running · 0 / 1 done')).toBeInTheDocument()
      expect(screen.getByText('Alpha paper')).toBeInTheDocument()
      expect(screen.getByTestId('audit-event-SUPERVISOR_START')).toHaveTextContent(
        'Starting batch processing: 1 documents',
      )

      // Stale recent-batch GET now resolves — must be ignored cleanly
      await act(async () => {
        resolveRecentBatch(jsonResponse({
          id: 'batch-stale-history',
          flow_id: 'flow-old',
          flow_name: 'Stale History Run',
          status: 'completed',
          total_documents: 1,
          completed_documents: 1,
          failed_documents: 0,
          skipped_documents: 0,
          review_pending_documents: 0,
          review_exhausted_documents: 0,
          interrupted_documents: 0,
          created_at: '2026-04-01T00:00:00Z',
          documents: [{
            id: 'bd-stale', document_id: 'doc-stale', document_title: 'Stale paper', position: 0,
            status: 'completed', result_files: [],
          }],
        }))
      })

      expect(screen.getByText('Running · 0 / 1 done')).toBeInTheDocument()
      expect(screen.getByText('Alpha paper')).toBeInTheDocument()
      expect(screen.queryByText('Stale paper')).not.toBeInTheDocument()
      expect(screen.queryByText(/Completed ·/)).not.toBeInTheDocument()
      expect(screen.getByTestId('audit-event-SUPERVISOR_START')).toHaveTextContent(
        'Starting batch processing: 1 documents',
      )
    })

    it('validates each document row inside parseCreatedBatchResponse and rejects malformed rows', () => {
      const validBase = {
        id: 'batch-1',
        flow_id: 'flow-1',
        status: 'pending',
        total_documents: 1,
        completed_documents: 0,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        documents: [{
          id: 'bd-1',
          document_id: 'doc-1',
          position: 0,
          status: 'pending',
          result_files: [],
        }],
      }

      expect(parseCreatedBatchResponse(validBase).documents).toHaveLength(1)

      expect(() => parseCreatedBatchResponse({
        ...validBase,
        documents: [{ id: 'bd-1', document_id: 'doc-1', position: 0, status: 'pending' }],
      })).toThrow('omitted or corrupted the canonical result_files manifest')

      expect(() => parseCreatedBatchResponse({
        ...validBase,
        documents: [{ id: 'bd-1', document_id: 'doc-1', position: 0, status: 'bogus', result_files: [] }],
      })).toThrow('Batch creation response document[0] event omitted or corrupted the canonical status field')

      expect(() => parseCreatedBatchResponse({
        ...validBase,
        documents: [null],
      })).toThrow('Batch creation response document[0] must be an object')
    })
  })

  describe('full-width paper queue & collapsible Audit Log redesign (KANBAN-2262)', () => {
    it('renders centered empty state when no documents are selected and keeps Audit Log collapsed by default', async () => {
      renderPage([])

      expect(screen.getByRole('heading', { name: 'Batch' })).toBeInTheDocument()
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('No papers selected')
      expect(screen.getByText('No documents selected')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Select documents' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()

      const auditToggle = screen.getByRole('button', { name: /Audit Log/ })
      expect(auditToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()

      // 1-click toggle opens and closes the collapsible right Audit Log drawer
      fireEvent.click(auditToggle)
      expect(auditToggle).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByTestId('audit-panel')).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Close audit log' }))
      expect(auditToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()
    })

    it('renders the 5-column full-width paper table on Setup and surfaces invalid flow validation errors', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-bad', user_id: 7, name: 'Chat Only Flow', description: 'Missing file output',
              step_count: 1, execution_count: 0, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-bad/validate-batch') {
          return Promise.resolve(jsonResponse({
            valid: false,
            errors: ['Flow must include a file output formatter for batch processing.'],
          }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([
        { id: 'doc-1', title: 'Alpha paper' },
        { id: 'doc-2', title: 'Beta paper' },
      ])

      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('Setup · 2 papers')
      const table = screen.getByRole('table', { name: 'Batch paper queue' })
      expect(within(table).getByRole('columnheader', { name: 'Status' })).toBeInTheDocument()
      expect(within(table).getByRole('columnheader', { name: 'Paper' })).toBeInTheDocument()
      expect(within(table).getByRole('columnheader', { name: 'Reading' })).toBeInTheDocument()
      expect(within(table).getByRole('columnheader', { name: 'Progress / Output' })).toBeInTheDocument()
      expect(within(table).getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Change papers' })).toBeInTheDocument()

      // Select an invalid flow -> shows warning icon + error alert and keeps Run batch disabled
      const flowSelect = screen.getByRole('combobox', { name: 'Curation flow' })
      await waitFor(() => expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true'))
      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Chat Only Flow' }))

      expect(await screen.findByText('Flow must include a file output formatter for batch processing.')).toBeInTheDocument()
      expect(screen.getByLabelText('Flow validation warning')).toBeInTheDocument()
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('Setup · 2 papers')
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()
    })

    it('surfaces HTTP 422 contract findings, HTTP 403 string details, and HTTP 500 fallback errors from validate-batch', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [
              {
                id: 'flow-direct-export', user_id: 7, name: 'Direct Export Flow', description: 'Selected fields TSV',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
              {
                id: 'flow-forbidden', user_id: 7, name: 'Restricted Flow', description: 'Unavailable agent',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
              {
                id: 'flow-server-error', user_id: 7, name: 'Broken Server Flow', description: 'Triggers 500',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
            ],
            total: 3, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-direct-export/validate-batch') {
          return Promise.resolve(jsonResponse({
            detail: {
              code: 'flow_execution_contract_invalid',
              findings: [
                {
                  code: 'direct_export_unavailable',
                  severity: 'error',
                  node_id: 'task_output',
                  path: 'flow_definition.nodes.task_output.data.projection_plan',
                  message: 'Direct export is not enabled on this server.',
                  fix_hint: 'Ask an administrator to enable direct export on this server, or switch the output step to an agent-formatted export.',
                },
              ],
            },
          }, 422))
        }
        if (url === '/api/flows/flow-forbidden/validate-batch') {
          return Promise.resolve(jsonResponse({
            detail: 'Flow contains unavailable agents',
          }, 403))
        }
        if (url === '/api/flows/flow-server-error/validate-batch') {
          return Promise.resolve(new Response('Internal Server Error', {
            status: 500,
            headers: { 'Content-Type': 'text/plain' },
          }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])

      const flowSelect = screen.getByRole('combobox', { name: 'Curation flow' })
      await waitFor(() => expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true'))

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Direct Export Flow' }))
      expect(
        await screen.findByText(
          'Direct export is not enabled on this server. Ask an administrator to enable direct export on this server, or switch the output step to an agent-formatted export.',
        ),
      ).toBeInTheDocument()
      expect(screen.getByLabelText('Flow validation warning')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Restricted Flow' }))
      expect(await screen.findByText('Flow contains unavailable agents')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Broken Server Flow' }))
      expect(await screen.findByText('Failed to validate flow (HTTP 500)')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Run batch' })).toBeDisabled()
    })

    it('surfaces HTTP 422 contract findings when POST /api/batches fails', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Direct Export Flow', description: 'Selected fields TSV',
              step_count: 2, execution_count: 0, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({
            valid: true,
            errors: [],
            has_file_output: true,
            has_curation_handoff: false,
          }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          return Promise.resolve(jsonResponse({
            detail: {
              code: 'flow_execution_contract_invalid',
              findings: [
                {
                  code: 'direct_export_unavailable',
                  severity: 'error',
                  message: 'Direct export is not enabled on this server.',
                },
              ],
            },
          }, 422))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])

      const flowSelect = screen.getByRole('combobox', { name: 'Curation flow' })
      await waitFor(() => expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true'))
      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Direct Export Flow' }))

      const runButton = screen.getByRole('button', { name: 'Run batch' })
      await waitFor(() => expect(runButton).toBeEnabled())
      fireEvent.click(runButton)

      expect(await screen.findByText('Direct export is not enabled on this server.')).toBeInTheDocument()
    })

    it('formats indexed validation paths, renders multiple error findings, and ignores non-error or hint-only findings', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [
              {
                id: 'flow-multi-errors', user_id: 7, name: 'Multi Error Flow', description: 'Two error findings',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
              {
                id: 'flow-non-error-findings', user_id: 7, name: 'Warning Only Flow', description: 'Only warning findings',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
              {
                id: 'flow-indexed-start', user_id: 7, name: 'Indexed Start Error Flow', description: 'Fails start with indexed loc',
                step_count: 2, execution_count: 0, last_executed_at: null,
                created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
              },
            ],
            total: 3, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-multi-errors/validate-batch') {
          return Promise.resolve(jsonResponse({
            detail: {
              code: 'flow_execution_contract_invalid',
              findings: [
                { severity: 'warning', message: 'Advisory warning should not display.' },
                { severity: 'error', fix_hint: 'Hint-only finding should not display.' },
                {
                  severity: 'error',
                  message: 'First revision mismatch.',
                  fix_hint: 'Re-select the agent revision.',
                },
                {
                  severity: 'error',
                  message: 'Second revision mismatch.',
                },
              ],
            },
          }, 422))
        }
        if (url === '/api/flows/flow-non-error-findings/validate-batch') {
          return Promise.resolve(jsonResponse({
            detail: {
              code: 'flow_execution_contract_invalid',
              findings: [
                { severity: 'warning', message: 'Non-blocking warning.' },
                { severity: 'info', message: 'Informational note.' },
              ],
            },
          }, 422))
        }
        if (url === '/api/flows/flow-indexed-start/validate-batch') {
          return Promise.resolve(jsonResponse({
            valid: true,
            errors: [],
            has_file_output: true,
            has_curation_handoff: false,
          }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          return Promise.resolve(jsonResponse({
            detail: [
              { loc: ['body', 'documents', 0, 'selected_file_ids', 1], msg: 'Invalid file selection' },
              { loc: ['body', 'flow_id'], msg: 'Field required' },
            ],
          }, 422))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])

      const flowSelect = screen.getByRole('combobox', { name: 'Curation flow' })
      await waitFor(() => expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true'))

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Multi Error Flow' }))
      expect(await screen.findByText('First revision mismatch. Re-select the agent revision.')).toBeInTheDocument()
      expect(screen.getByText('Second revision mismatch.')).toBeInTheDocument()
      expect(screen.queryByText('Advisory warning should not display.')).not.toBeInTheDocument()
      expect(screen.queryByText('Hint-only finding should not display.')).not.toBeInTheDocument()

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Warning Only Flow' }))
      expect(await screen.findByText('Failed to validate flow (HTTP 422)')).toBeInTheDocument()
      expect(screen.queryByText('Non-blocking warning.')).not.toBeInTheDocument()

      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Indexed Start Error Flow' }))
      const runButton = screen.getByRole('button', { name: 'Run batch' })
      await waitFor(() => expect(runButton).toBeEnabled())
      fireEvent.click(runButton)

      expect(
        await screen.findByText('documents[0].selected_file_ids[1]: Invalid file selection; flow_id: Field required'),
      ).toBeInTheDocument()
    })

    it('opens Audit Log automatically while Running, respects manual close across live SSE updates, auto-collapses on BATCH_COMPLETE, and supports Cancel batch', async () => {
      let cancelCalled = false
      mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE })
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return defaultViewerFilesResponse(docId)
        }
        if (url === '/api/batches') return jsonResponse({ batches: [] })
        if (url === '/api/batches?status=active') return jsonResponse({ batches: [liveBatch] })
        if (url === '/api/batches/batch-live') {
          return jsonResponse({
            ...liveBatch,
            documents: [{
              id: 'batch-doc-1', document_id: 'doc-1', document_title: 'Alpha paper',
              position: 0, status: 'processing', result_files: [],
            }],
          })
        }
        if (url === '/api/batches/batch-live/cancel' && init?.method === 'POST') {
          cancelCalled = true
          return jsonResponse({ status: 'cancelling' })
        }
        throw new Error(`Unexpected fetch: ${url}`)
      })

      renderPage()
      await waitFor(() => expect(MockEventSource.instances).toHaveLength(1))

      // Open by default during Running
      const auditToggle = screen.getByRole('button', { name: /Audit Log/ })
      expect(auditToggle).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByTestId('audit-panel')).toBeInTheDocument()
      expect(screen.getByText('Live')).toBeInTheDocument()
      expect(screen.getByRole('combobox', { name: 'Curation flow' })).toHaveAttribute('aria-disabled', 'true')

      // Manual close while running stays closed even as live BATCH_STATUS & DOCUMENT_STATUS SSE events arrive
      fireEvent.click(screen.getByRole('button', { name: 'Close audit log' }))
      expect(auditToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()

      act(() => {
        MockEventSource.instances[0].emit({
          ...liveBatch,
          type: 'BATCH_STATUS',
          completed_documents: 0,
        })
        MockEventSource.instances[0].emit({
          ...liveDocument,
          status: 'processing',
        })
      })
      expect(auditToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()
      expect(Number(screen.getByTestId('audit-log-count').textContent)).toBeGreaterThan(0)

      // Reopen manually, then verify Cancel + BATCH_COMPLETE auto-collapses the open drawer
      fireEvent.click(auditToggle)
      expect(auditToggle).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByTestId('audit-panel')).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Cancel batch' }))
      await waitFor(() => expect(cancelCalled).toBe(true))

      act(() => {
        MockEventSource.instances[0].emit({
          ...liveBatch,
          type: 'BATCH_COMPLETE',
          status: 'cancelled',
          completed_documents: 0,
          partial_documents: 0,
        })
      })

      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('Cancelled')
      expect(auditToggle).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'New batch' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Download ZIP' })).toBeDisabled()
    })

    it('downloads ZIP and exposes multi-session Open in Curation picker on Completed batches', async () => {
      let zipRequested = false
      const createObjectURLSpy = vi.spyOn(window.URL, 'createObjectURL').mockReturnValue('blob:batch-zip')
      const revokeObjectURLSpy = vi.spyOn(window.URL, 'revokeObjectURL').mockImplementation(() => {})
      const anchorClickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

      const completedBatch = {
        id: 'batch-done-zip',
        flow_id: 'flow-1',
        flow_name: 'Evidence Flow',
        status: 'completed',
        total_documents: 1,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-04-03T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [completedBatch] }))
        }
        if (url === '/api/batches/batch-done-zip') {
          return Promise.resolve(jsonResponse({
            ...completedBatch,
            documents: [{
              id: 'bd-1',
              document_id: 'doc-1',
              document_title: 'Alpha paper',
              position: 0,
              status: 'completed',
              result_files: [{
                file_id: 'file-1',
                filename: 'results.tsv',
                download_url: '/api/files/file-1/download',
              }],
              review_session_ids: ['review-gene', 'review-allele'],
              adapter_keys: ['gene', 'allele'],
              flow_run_id: 'flow-run-1',
              origin_session_id: 'origin-1',
              processing_time_ms: 810,
            }],
          }))
        }
        if (url === '/api/batches/batch-done-zip/download-zip') {
          zipRequested = true
          return Promise.resolve(new Response(new Blob(['zip-bytes']), { status: 200 }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Evidence Flow'))
      await screen.findByText('Completed · 1 / 1 succeeded')

      // Collapsed by default on Completed
      expect(screen.getByRole('button', { name: /Audit Log/ })).toHaveAttribute('aria-expanded', 'false')
      expect(screen.queryByTestId('audit-panel')).not.toBeInTheDocument()

      // Direct Download ZIP CTA works
      const downloadZipButton = screen.getByRole('button', { name: 'Download ZIP' })
      expect(downloadZipButton).toBeEnabled()
      fireEvent.click(downloadZipButton)
      await waitFor(() => expect(zipRequested).toBe(true))

      // Multi-session Review & Curate handoff button opens chooser menu directly from Actions column
      fireEvent.click(screen.getByRole('button', { name: 'Open in Review & Curate' }))
      fireEvent.click(await screen.findByRole('button', { name: /gene — review-gene/ }))
      await waitFor(() => {
        expect(openCurationWorkspaceMock).toHaveBeenCalledWith(expect.objectContaining({
          sessionId: 'review-gene',
          queueFlowRunId: 'batch-done-zip',
        }))
      })

      createObjectURLSpy.mockRestore()
      revokeObjectURLSpy.mockRestore()
      anchorClickSpy.mockRestore()
    })

    it.each(['dark', 'light'] as const)('renders cleanly in %s theme mode', async (mode) => {
      render(
        <ThemeProvider theme={createAppTheme(mode)}>
          <MemoryRouter
            initialEntries={[{
              pathname: '/batch',
              state: {
                selectedDocumentIds: ['doc-1'],
                selectedDocuments: [{ id: 'doc-1', title: 'Alpha paper' }],
              },
            }]}
          >
            <BatchPage />
          </MemoryRouter>
        </ThemeProvider>,
      )

      expect(screen.getByRole('heading', { name: 'Batch' })).toBeInTheDocument()
      expect(await screen.findByRole('button', { name: 'Reading: Main paper' })).toBeInTheDocument()
      expect(screen.getByTestId('batch-status-pill')).toHaveTextContent('Setup · 1 paper')
    })

    it('surfaces pending-supplement warnings in Batch Setup and when viewing a completed batch run', async () => {
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Flow 1',
              step_count: 2, execution_count: 1, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/batches') {
          return Promise.resolve(jsonResponse({
            batches: [{
              id: 'batch-pending-hist', flow_id: 'flow-1', flow_name: 'Evidence Flow', status: 'completed',
              total_documents: 1, completed_documents: 1, failed_documents: 0, skipped_documents: 0,
              review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
              created_at: '2026-04-03T00:00:00Z',
            }],
          }))
        }
        if (url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/batches/batch-pending-hist') {
          return Promise.resolve(jsonResponse({
            id: 'batch-pending-hist',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'completed',
            total_documents: 1,
            completed_documents: 1,
            failed_documents: 0,
            skipped_documents: 0,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            documents: [{
              id: 'bd-1',
              document_id: 'doc-1',
              document_title: 'Alpha paper',
              position: 0,
              status: 'completed',
              selected_file_ids: ['f-main'],
              files_read: [{ file_id: 'f-main', file_name: 'paper.pdf', role: 'main', removed: false }],
              pending_supplements: [
                { pending_key: 'k-live-2', display_name: 'Figure_S2.pdf', state: 'adding', pause_reason: null },
              ],
              extraction_pending_supplements: [
                { pending_key: 'k-hist-1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
                { pending_key: 'k-live-2', display_name: 'Figure_S2.pdf', state: 'waiting', pause_reason: null },
              ],
              skip_reason: null,
              result_files: [],
              review_session_ids: [],
            }],
          }))
        }
        if (url === '/api/pdf-viewer/documents/doc-1/files') {
          return Promise.resolve(jsonResponse({
            document_id: 'doc-1',
            files: [{
              file_id: 'f-main',
              role: 'main',
              display_name: 'paper.pdf',
              display_mode: 'local_pdf',
              status: 'ready',
              tab_order: 0,
              page_count: 10,
              content_url: '/api/pdf-viewer/documents/doc-1/files/f-main/content',
              download_url: '/api/weaviate/documents/doc-1/files/f-main/download',
              text_url: null,
            }],
            pending_supplements: [
              { pending_key: 'k-hist-1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])
      expect(await screen.findByTestId('batch-setup-pending-supplements-alert')).toHaveTextContent(
        '1 paper in this batch still has pending supplements',
      )
      expect(screen.getByTestId('batch-setup-pending-warning-doc-1')).toHaveTextContent('Table_S1.xlsx')
      expect(screen.getByRole('button', { name: 'Reading: Main paper, 1 pending' })).toBeInTheDocument()

      fireEvent.click(await screen.findByText('Evidence Flow'))
      const runNote = await screen.findByTestId('batch-run-pending-warning-doc-1')
      expect(runNote).toHaveTextContent('1 supplement is still being added (Figure_S2.pdf)')
      expect(runNote).toHaveTextContent(
        '1 supplement was pending for this extraction and was not read (Table_S1.xlsx)',
      )
    })

    it('background Setup refresh preserves interactivity and auto-selects newly ready supplements under All files', async () => {
      let filesFetchCount = 0
      const submittedBodies: Array<{ documents: Array<{ document_id: string; selected_file_ids: string[] }> }> = []

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Flow 1',
              step_count: 2, execution_count: 1, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          submittedBodies.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            id: 'batch-after-refresh',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'pending',
            total_documents: 1,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 0,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            started_at: null,
            completed_at: null,
            documents: [{
              id: 'bd-1',
              document_id: 'doc-1',
              document_title: 'Alpha paper',
              position: 0,
              status: 'pending',
              selected_file_ids: ['f-main', 'f-supp1'],
              files_read: null,
              result_files: [],
            }],
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [] }))
        }
        if (url === '/api/batches' || url.startsWith('/api/batches?status=terminal') || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/pdf-viewer/documents/doc-1/files') {
          filesFetchCount += 1
          if (filesFetchCount === 1) {
            return Promise.resolve(jsonResponse({
              document_id: 'doc-1',
              files: [{
                file_id: 'f-main',
                role: 'main',
                display_name: 'paper.pdf',
                display_mode: 'local_pdf',
                status: 'ready',
                tab_order: 0,
                page_count: 10,
                content_url: '/api/pdf-viewer/documents/doc-1/files/f-main/content',
                download_url: '/api/weaviate/documents/doc-1/files/f-main/download',
                text_url: null,
              }],
              pending_supplements: [
                { pending_key: 'k-s1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
              ],
            }))
          }
          return Promise.resolve(jsonResponse({
            document_id: 'doc-1',
            files: [
              {
                file_id: 'f-main',
                role: 'main',
                display_name: 'paper.pdf',
                display_mode: 'local_pdf',
                status: 'ready',
                tab_order: 0,
                page_count: 10,
                content_url: '/api/pdf-viewer/documents/doc-1/files/f-main/content',
                download_url: '/api/weaviate/documents/doc-1/files/f-main/download',
                text_url: null,
              },
              {
                file_id: 'f-supp1',
                role: 'supplement',
                display_name: 'Table_S1.xlsx',
                display_mode: 'text',
                status: 'ready',
                tab_order: 1,
                page_count: null,
                content_url: null,
                download_url: '/api/weaviate/documents/doc-1/files/f-supp1/download',
                text_url: '/api/pdf-viewer/documents/doc-1/files/f-supp1/text',
              },
            ],
            pending_supplements: [],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])
      expect(await screen.findByRole('button', { name: 'Reading: Main paper, 1 pending' })).toBeInTheDocument()

      // Simulate cross-tab paper-files refresh when Table_S1.xlsx becomes ready.
      act(() => {
        window.dispatchEvent(
          new StorageEvent('storage', {
            key: 'agr:paper-files-refresh',
            newValue: JSON.stringify({
              documentId: 'doc-1',
              timestamp: Date.now(),
              nonce: 'refresh-1',
              senderId: 'other-tab',
            }),
          }),
        )
      })

      expect(await screen.findByRole('button', { name: 'Reading: Both files' })).toBeInTheDocument()
      expect(screen.queryByTestId('batch-setup-pending-supplements-alert')).not.toBeInTheDocument()

      // Select the flow and start the batch — both main + newly ready supplement must be submitted.
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Curation flow' }))
      fireEvent.click(await screen.findByRole('option', { name: 'Evidence Flow' }))
      const startBtn = await screen.findByRole('button', { name: 'Run batch' })
      await waitFor(() => expect(startBtn).toBeEnabled())
      fireEvent.click(startBtn)
      await waitFor(() => expect(submittedBodies.length).toBe(1))
      expect(submittedBodies[0]!.documents).toEqual([
        { document_id: 'doc-1', selected_file_ids: ['f-main', 'f-supp1'] },
      ])
    })

    it('retains untouched paper B shortcut when customizing paper A so B selects its first ready supplement', async () => {
      let docBFetchCount = 0
      const submittedBodies: Array<{ documents: Array<{ document_id: string; selected_file_ids: string[] }> }> = []

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url === `/api/flows?page=1&page_size=${DEFAULT_FLOW_LIST_PAGE_SIZE}`) {
          return Promise.resolve(jsonResponse({
            flows: [{
              id: 'flow-1', user_id: 7, name: 'Evidence Flow', description: 'Flow 1',
              step_count: 2, execution_count: 1, last_executed_at: null,
              created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z',
            }],
            total: 1, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          submittedBodies.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            id: 'batch-shortcut',
            flow_id: 'flow-1',
            flow_name: 'Evidence Flow',
            status: 'pending',
            total_documents: 2,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 0,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            created_at: '2026-04-03T00:00:00Z',
            started_at: null,
            completed_at: null,
            documents: [
              { id: 'bd-a', document_id: 'doc-a', document_title: 'Paper A', position: 0, status: 'pending', selected_file_ids: ['a-main'], files_read: null, result_files: [] },
              { id: 'bd-b', document_id: 'doc-b', document_title: 'Paper B', position: 1, status: 'pending', selected_file_ids: ['b-supp1'], files_read: null, result_files: [] },
            ],
          }))
        }
        if (url === '/api/flows/flow-1/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [] }))
        }
        if (url === '/api/batches' || url.startsWith('/api/batches?status=terminal') || url.startsWith('/api/batches?status=active')) {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/pdf-viewer/documents/doc-a/files') {
          return Promise.resolve(jsonResponse({
            document_id: 'doc-a',
            files: [
              {
                file_id: 'a-main', role: 'main', display_name: 'a.pdf', display_mode: 'local_pdf',
                status: 'ready', tab_order: 0, page_count: 8,
                content_url: '/api/pdf-viewer/documents/doc-a/files/a-main/content',
                download_url: '/api/weaviate/documents/doc-a/files/a-main/download', text_url: null,
              },
              {
                file_id: 'a-supp1', role: 'supplement', display_name: 'A_S1.xlsx', display_mode: 'text',
                status: 'ready', tab_order: 1, page_count: null, content_url: null,
                download_url: '/api/weaviate/documents/doc-a/files/a-supp1/download',
                text_url: '/api/pdf-viewer/documents/doc-a/files/a-supp1/text',
              },
            ],
            pending_supplements: [],
          }))
        }
        if (url === '/api/pdf-viewer/documents/doc-b/files') {
          docBFetchCount += 1
          if (docBFetchCount === 1) {
            return Promise.resolve(jsonResponse({
              document_id: 'doc-b',
              files: [{
                file_id: 'b-main', role: 'main', display_name: 'b.pdf', display_mode: 'local_pdf',
                status: 'ready', tab_order: 0, page_count: 6,
                content_url: '/api/pdf-viewer/documents/doc-b/files/b-main/content',
                download_url: '/api/weaviate/documents/doc-b/files/b-main/download', text_url: null,
              }],
              pending_supplements: [
                { pending_key: 'k-b1', display_name: 'B_S1.xlsx', state: 'waiting', pause_reason: null },
              ],
            }))
          }
          return Promise.resolve(jsonResponse({
            document_id: 'doc-b',
            files: [
              {
                file_id: 'b-main', role: 'main', display_name: 'b.pdf', display_mode: 'local_pdf',
                status: 'ready', tab_order: 0, page_count: 6,
                content_url: '/api/pdf-viewer/documents/doc-b/files/b-main/content',
                download_url: '/api/weaviate/documents/doc-b/files/b-main/download', text_url: null,
              },
              {
                file_id: 'b-supp1', role: 'supplement', display_name: 'B_S1.xlsx', display_mode: 'text',
                status: 'ready', tab_order: 1, page_count: null, content_url: null,
                download_url: '/api/weaviate/documents/doc-b/files/b-supp1/download',
                text_url: '/api/pdf-viewer/documents/doc-b/files/b-supp1/text',
              },
            ],
            pending_supplements: [],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([
        { id: 'doc-a', title: 'Paper A' },
        { id: 'doc-b', title: 'Paper B' },
      ])

      expect(await screen.findByRole('button', { name: 'Reading: Both files' })).toBeInTheDocument()
      expect(await screen.findByRole('button', { name: 'Reading: Main paper, 1 pending' })).toBeInTheDocument()

      // Apply "Supplements" shortcut across both papers, then customize Paper A.
      fireEvent.click(screen.getByRole('button', { name: 'Supplements' }))
      const paperAMenuBtn = await screen.findByRole('button', { name: 'Reading: A_S1.xlsx' })
      fireEvent.click(paperAMenuBtn)
      fireEvent.click(await screen.findByText('a.pdf'))
      fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })

      // Paper B's first supplement now finishes converting; Paper B must still honor "Supplements"!
      act(() => {
        window.dispatchEvent(
          new StorageEvent('storage', {
            key: 'agr:paper-files-refresh',
            newValue: JSON.stringify({
              documentId: 'doc-b',
              timestamp: Date.now(),
              nonce: 'refresh-b',
              senderId: 'other-tab',
            }),
          }),
        )
      })

      await waitFor(() => {
        expect(screen.queryByRole('button', { name: /pending/i })).not.toBeInTheDocument()
      })

      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Curation flow' }))
      fireEvent.click(await screen.findByRole('option', { name: 'Evidence Flow' }))
      const startBtn = await screen.findByRole('button', { name: 'Run batch' })
      await waitFor(() => expect(startBtn).toBeEnabled())
      fireEvent.click(startBtn)

      await waitFor(() => expect(submittedBodies.length).toBe(1))
      expect(submittedBodies[0]!.documents).toEqual([
        { document_id: 'doc-a', selected_file_ids: ['a-main', 'a-supp1'] },
        { document_id: 'doc-b', selected_file_ids: ['b-supp1'] },
      ])
    })

    it('renders accurate flow capabilities and Also send to Review & Curate switch across files-only and handoff flows', async () => {
      const submittedBodies: Array<Record<string, unknown>> = []
      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if ((url === '/api/batches' || url === '/api/batches?status=active') && init?.method !== 'POST') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({
            flows: [
              { id: 'flow-files', name: 'Files Only Flow', description: '', node_count: 2, edge_count: 1, created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z' },
              { id: 'flow-handoff', name: 'Handoff Only Flow', description: '', node_count: 2, edge_count: 1, created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z' },
              { id: 'flow-hybrid', name: 'Hybrid Flow', description: '', node_count: 3, edge_count: 2, created_at: '2026-04-02T00:00:00Z', updated_at: '2026-04-03T00:00:00Z' },
            ],
            total: 3, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/flows/flow-files/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [], has_file_output: true, has_curation_handoff: false }))
        }
        if (url === '/api/flows/flow-handoff/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [], has_file_output: false, has_curation_handoff: true }))
        }
        if (url === '/api/flows/flow-hybrid/validate-batch') {
          return Promise.resolve(jsonResponse({ valid: true, errors: [], has_file_output: true, has_curation_handoff: true }))
        }
        if (url.startsWith('/api/pdf-viewer/documents/') && url.endsWith('/files')) {
          const docId = url.split('/')[4]
          return Promise.resolve(defaultViewerFilesResponse(docId))
        }
        if (url === '/api/batches' && init?.method === 'POST') {
          submittedBodies.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            id: 'batch-opt-in',
            flow_id: 'flow-files',
            flow_name: 'Files Only Flow',
            status: 'pending',
            total_documents: 1,
            completed_documents: 0,
            failed_documents: 0,
            skipped_documents: 0,
            review_pending_documents: 0,
            review_exhausted_documents: 0,
            interrupted_documents: 0,
            send_to_curation: true,
            created_at: '2026-12-08T00:00:00Z',
            started_at: null,
            completed_at: null,
            documents: [{
              id: 'bd-opt-1',
              document_id: 'doc-1',
              document_title: 'Alpha paper',
              position: 0,
              status: 'pending',
              result_files: [],
            }],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Alpha paper' }])
      await screen.findByRole('button', { name: 'Reading: Main paper' })

      // Select handoff-only flow -> locked ON with Included in flow pill
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Curation flow' }))
      fireEvent.click(await screen.findByRole('option', { name: 'Handoff Only Flow' }))
      expect(await screen.findByText('PDF input · Review & Curate')).toBeInTheDocument()
      const lockedSwitch = screen.getByRole('switch', { name: 'Also send to Review & Curate' })
      expect(lockedSwitch).toBeChecked()
      expect(lockedSwitch).toBeDisabled()
      expect(screen.getByTestId('included-in-flow-pill')).toHaveTextContent('Included in flow')

      // Select hybrid flow -> shows combined capability summary
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Curation flow' }))
      fireEvent.click(await screen.findByRole('option', { name: 'Hybrid Flow' }))
      expect(await screen.findByText('PDF input · File output + Review & Curate')).toBeInTheDocument()

      // Select files-only flow -> defaults OFF, toggle ON sends send_to_curation: true
      fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Curation flow' }))
      fireEvent.click(await screen.findByRole('option', { name: 'Files Only Flow' }))
      expect(await screen.findByText('PDF input · File output')).toBeInTheDocument()
      const filesSwitch = screen.getByRole('switch', { name: 'Also send to Review & Curate' })
      expect(filesSwitch).not.toBeChecked()
      expect(filesSwitch).toBeEnabled()
      expect(screen.queryByTestId('included-in-flow-pill')).not.toBeInTheDocument()

      fireEvent.click(filesSwitch)
      expect(filesSwitch).toBeChecked()

      fireEvent.click(screen.getByRole('button', { name: 'Run batch' }))
      await waitFor(() => expect(submittedBodies).toHaveLength(1))
      expect(submittedBodies[0]).toMatchObject({
        flow_id: 'flow-files',
        send_to_curation: true,
      })
    })

    it('supports post-batch Send to Review & Curate, hides dead disabled icon, and shows handoff-only queue CTA', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      const completedBatch = {
        id: 'batch-files-post',
        flow_id: 'flow-1',
        flow_name: 'Files Flow',
        status: 'completed',
        total_documents: 2,
        completed_documents: 2,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [completedBatch] }))
        }
        if (url === '/api/batches/batch-files-post') {
          return Promise.resolve(jsonResponse({
            ...completedBatch,
            documents: [
              {
                id: 'bd-1',
                document_id: 'doc-sendable',
                document_title: 'Sendable paper',
                position: 0,
                status: 'completed',
                result_files: [{
                  file_id: 'file-1',
                  filename: 'genes.tsv',
                  download_url: '/api/files/file-1/download',
                }],
                review_session_ids: null,
                extraction_result_ids: ['ext-1'],
                extraction_result_refs: [{ extraction_result_id: 'ext-1', adapter_key: 'gene', candidate_count: 3 }],
                flow_run_id: 'batch-files-post',
              },
              {
                id: 'bd-2',
                document_id: 'doc-empty',
                document_title: 'Empty paper',
                position: 1,
                status: 'completed',
                result_files: [],
                review_session_ids: null,
                extraction_result_ids: ['ext-2'],
                extraction_result_refs: [{ extraction_result_id: 'ext-2', adapter_key: 'gene', candidate_count: 0 }],
                flow_run_id: 'batch-files-post',
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-files-post/curation-sessions' && init?.method === 'POST') {
          handoffCalls.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            batch_id: 'batch-files-post',
            flow_run_id: 'batch-files-post',
            prepared_session_ids: ['sess-new-1'],
            created_count: 1,
            reused_count: 0,
            skipped_count: 0,
            failed_count: 0,
            documents: [{
              batch_document_id: 'bd-1',
              document_id: 'doc-sendable',
              status: 'created',
              review_session_ids: ['sess-new-1'],
              adapter_keys: ['gene'],
            }],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Files Flow'))
      await screen.findByText('Completed · 2 / 2 succeeded')

      // Dead disabled icon is gone; header shows Send to Review & Curate (1) beside Download ZIP
      expect(screen.queryByRole('button', { name: /unavailable/i })).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Download ZIP' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Send to Review & Curate (1)' })).toBeInTheDocument()

      // Only the sendable paper row has Send to Review & Curate (empty paper has none)
      const rowSendButtons = screen.getAllByRole('button', { name: 'Send to Review & Curate' })
      expect(rowSendButtons).toHaveLength(1)

      fireEvent.click(rowSendButtons[0])
      await waitFor(() => expect(handoffCalls).toEqual([{ document_ids: ['doc-sendable'] }]))

      // Row flips to Open in Review & Curate → and header promotes Open Review & Curate Queue (1) →
      expect(await screen.findByRole('button', { name: 'Open in Review & Curate →' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Open Review & Curate Queue (1) →' })).toBeInTheDocument()
    })

    it('renders concise session-ready output copy and primary queue CTA on handoff-only completed batches', async () => {
      const handoffBatch = {
        id: 'batch-handoff-only',
        flow_id: 'flow-h',
        flow_name: 'Handoff Flow',
        status: 'completed',
        total_documents: 1,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [handoffBatch] }))
        }
        if (url === '/api/batches/batch-handoff-only') {
          return Promise.resolve(jsonResponse({
            ...handoffBatch,
            documents: [{
              id: 'bd-h1',
              document_id: 'doc-h1',
              document_title: 'Handoff paper',
              position: 0,
              status: 'completed',
              result_files: [],
              review_session_ids: ['sess-h1'],
              adapter_keys: ['gene'],
              flow_run_id: 'batch-handoff-only',
            }],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Handoff Flow'))
      await screen.findByText('1 review session ready')
      expect(screen.queryByText('Finished')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Download ZIP' })).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Open Review & Curate Queue (1) →' })).toBeInTheDocument()
    })

    it('shows inline row reasons and batch summary alert when sending to Review & Curate has skipped or failed papers', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      const mixedBatch = {
        id: 'batch-mixed-send',
        flow_id: 'flow-f',
        flow_name: 'Files Only Flow',
        status: 'completed',
        total_documents: 3,
        completed_documents: 3,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [mixedBatch] }))
        }
        if (url === '/api/batches/batch-mixed-send') {
          return Promise.resolve(jsonResponse({
            ...mixedBatch,
            documents: [
              {
                id: 'bd-ok',
                document_id: 'doc-ok',
                document_title: 'Good paper',
                position: 0,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 'ok.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-1', candidate_count: 2 }],
              },
              {
                id: 'bd-skip',
                document_id: 'doc-skip',
                document_title: 'Unverified paper',
                position: 1,
                status: 'completed',
                result_files: [{ file_id: 'f2', filename: 'skip.tsv', download_url: '/api/files/f2/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-2', candidate_count: 1 }],
              },
              {
                id: 'bd-fail',
                document_id: 'doc-fail',
                document_title: 'Removed-file paper',
                position: 2,
                status: 'completed',
                result_files: [{ file_id: 'f3', filename: 'fail.tsv', download_url: '/api/files/f3/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-3', candidate_count: 1 }],
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-mixed-send/curation-sessions' && init?.method === 'POST') {
          handoffCalls.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            batch_id: 'batch-mixed-send',
            flow_run_id: 'batch-mixed-send',
            prepared_session_ids: ['sess-ok'],
            created_count: 1,
            reused_count: 0,
            skipped_count: 1,
            failed_count: 1,
            documents: [
              {
                batch_document_id: 'bd-ok',
                document_id: 'doc-ok',
                status: 'created',
                review_session_ids: ['sess-ok'],
                adapter_keys: ['gene'],
              },
              {
                batch_document_id: 'bd-skip',
                document_id: 'doc-skip',
                status: 'skipped',
                review_session_ids: [],
                adapter_keys: [],
                reason: 'No extracted records available for Review & Curate',
              },
              {
                batch_document_id: 'bd-fail',
                document_id: 'doc-fail',
                status: 'failed',
                review_session_ids: [],
                adapter_keys: [],
                reason: 'This paper’s extracted records reference a file that was removed after extraction.',
                error_code: 'result_quotes_removed_file',
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Files Only Flow'))
      fireEvent.click(await screen.findByRole('button', { name: 'Send to Review & Curate (3)' }))

      await waitFor(() => {
        expect(handoffCalls).toEqual([{ document_ids: ['doc-ok', 'doc-skip', 'doc-fail'] }])
      })
      const summaryAlert = await screen.findByTestId('batch-curation-send-summary-alert')
      expect(summaryAlert).toHaveTextContent(
        '1 sent to Review & Curate · 1 skipped (no extracted records) · 1 failed — see row details',
      )
      expect(screen.getByTestId('batch-doc-curation-notice-doc-skip')).toHaveTextContent(
        'Skipped for Review & Curate: No extracted records available for Review & Curate',
      )
      expect(screen.getByTestId('batch-doc-curation-notice-doc-fail')).toHaveTextContent(
        'Could not send to Review & Curate: This paper’s extracted records reference a file that was removed after extraction.',
      )
      expect(screen.queryByTestId('batch-doc-curation-notice-doc-ok')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Open Review & Curate Queue (1) →' })).toBeInTheDocument()
    })

    it('ignores stale validation responses when switching flows quickly', async () => {
      let resolveFirstValidation!: (value: Response) => void
      const firstValidationPromise = new Promise<Response>((resolve) => {
        resolveFirstValidation = resolve
      })

      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({
            flows: [
              { id: 'flow-handoff', name: 'Handoff Flow' },
              { id: 'flow-files', name: 'Files Flow' },
            ],
            total: 2,
            page: 1,
            page_size: DEFAULT_FLOW_LIST_PAGE_SIZE,
          }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [] }))
        }
        if (url === '/api/documents/doc-1/files') {
          return Promise.resolve(jsonResponse({
            document_id: 'doc-1',
            files: [{ id: 'file-1', display_name: 'main.pdf', role: 'main', status: 'ready' }],
            pending_supplements: [],
          }))
        }
        if (url === '/api/flows/flow-handoff/validate-batch') {
          return firstValidationPromise
        }
        if (url === '/api/flows/flow-files/validate-batch') {
          return Promise.resolve(jsonResponse({
            valid: true,
            errors: [],
            has_file_output: true,
            has_curation_handoff: false,
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage([{ id: 'doc-1', title: 'Paper 1' }])
      const flowSelect = await screen.findByLabelText('Curation flow')
      await waitFor(() => {
        expect(flowSelect).not.toHaveAttribute('aria-disabled', 'true')
      })

      // Select slow handoff flow first, then immediately switch to files-only flow.
      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Handoff Flow' }))
      fireEvent.mouseDown(flowSelect)
      fireEvent.click(await screen.findByRole('option', { name: 'Files Flow' }))

      await screen.findByText('PDF input · File output')

      // Resolve stale handoff validation response late; files-only validation must remain active.
      resolveFirstValidation(jsonResponse({
        valid: true,
        errors: [],
        has_file_output: false,
        has_curation_handoff: true,
      }))
      await waitFor(() => {
        expect(screen.getByText('PDF input · File output')).toBeInTheDocument()
      })
      expect(screen.queryByText('Included in flow')).not.toBeInTheDocument()
    })

    it('exposes Review & Curate toolbar actions on a running batch with completed sendable papers', async () => {
      const runningBatch = {
        id: 'batch-running-curate',
        flow_id: 'flow-files',
        flow_name: 'Files Flow',
        status: 'running',
        total_documents: 2,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [runningBatch] }))
        }
        if (url === '/api/batches/batch-running-curate') {
          return Promise.resolve(jsonResponse({
            ...runningBatch,
            documents: [
              {
                id: 'bd-r1',
                document_id: 'doc-r1',
                document_title: 'Completed paper',
                position: 0,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 'r1.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-1', candidate_count: 2 }],
              },
              {
                id: 'bd-r2',
                document_id: 'doc-r2',
                document_title: 'Still processing paper',
                position: 1,
                status: 'processing',
                result_files: [],
                review_session_ids: [],
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      expect(await screen.findByRole('button', { name: 'Send to Review & Curate (1)' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Cancel batch' })).toBeInTheDocument()
    })

    it('restores persisted Review & Curate skip/failure notices and summary alert when reopening a completed batch', async () => {
      const reopenedBatch = {
        id: 'batch-reopened-notices',
        flow_id: 'flow-opt-in',
        flow_name: 'Opt-In Files Flow',
        status: 'completed',
        total_documents: 2,
        completed_documents: 2,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
        send_to_curation: true,
      }

      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [reopenedBatch] }))
        }
        if (url === '/api/batches/batch-reopened-notices') {
          return Promise.resolve(jsonResponse({
            ...reopenedBatch,
            documents: [
              {
                id: 'bd-ready',
                document_id: 'doc-ready',
                document_title: 'Ready paper',
                position: 0,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 'ready.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: ['sess-ready'],
                adapter_keys: ['gene'],
                review_details: null,
              },
              {
                id: 'bd-persisted-skip',
                document_id: 'doc-persisted-skip',
                document_title: 'Empty paper',
                position: 1,
                status: 'completed',
                result_files: [{ file_id: 'f2', filename: 'empty.tsv', download_url: '/api/files/f2/download' }],
                review_session_ids: [],
                review_details: {
                  curation_handoff: {
                    status: 'skipped',
                    reason: 'No extracted records available for Review & Curate',
                  },
                },
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Opt-In Files Flow'))

      expect(await screen.findByTestId('batch-curation-send-summary-alert')).toHaveTextContent(
        '1 ready in Review & Curate · 1 skipped (no extracted records) — see row details',
      )
      expect(screen.getByTestId('batch-doc-curation-notice-doc-persisted-skip')).toHaveTextContent(
        'Skipped for Review & Curate: No extracted records available for Review & Curate',
      )
      expect(screen.queryByTestId('batch-doc-curation-notice-doc-ready')).not.toBeInTheDocument()
    })

    it('sends only displayed sendable document IDs from the completed-batch toolbar, excluding prepared, failed, and empty papers', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      const mixedCompletedBatch = {
        id: 'batch-toolbar-subset',
        flow_id: 'flow-files',
        flow_name: 'Subset Files Flow',
        status: 'completed',
        total_documents: 5,
        completed_documents: 4,
        failed_documents: 1,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [mixedCompletedBatch] }))
        }
        if (url === '/api/batches/batch-toolbar-subset') {
          return Promise.resolve(jsonResponse({
            ...mixedCompletedBatch,
            documents: [
              {
                id: 'bd-already',
                document_id: 'doc-already',
                document_title: 'Already prepared paper',
                position: 0,
                status: 'completed',
                result_files: [],
                review_session_ids: ['sess-existing'],
                adapter_keys: ['gene'],
                extraction_result_refs: [{ extraction_result_id: 'er-0', candidate_count: 2 }],
              },
              {
                id: 'bd-empty',
                document_id: 'doc-empty',
                document_title: 'Zero records paper',
                position: 1,
                status: 'completed',
                result_files: [],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-1', candidate_count: 0 }],
              },
              {
                id: 'bd-send-1',
                document_id: 'doc-send-1',
                document_title: 'Sendable paper 1',
                position: 2,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 's1.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-2', candidate_count: 3 }],
              },
              {
                id: 'bd-send-2',
                document_id: 'doc-send-2',
                document_title: 'Sendable paper 2',
                position: 3,
                status: 'completed',
                result_files: [{ file_id: 'f2', filename: 's2.tsv', download_url: '/api/files/f2/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-3', candidate_count: 1 }],
              },
              {
                id: 'bd-failed',
                document_id: 'doc-failed',
                document_title: 'Failed paper',
                position: 4,
                status: 'failed',
                result_files: [],
                review_session_ids: [],
                error_message: 'Extraction failed',
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-toolbar-subset/curation-sessions' && init?.method === 'POST') {
          handoffCalls.push(JSON.parse(String(init.body)))
          return Promise.resolve(jsonResponse({
            batch_id: 'batch-toolbar-subset',
            flow_run_id: 'batch-toolbar-subset',
            prepared_session_ids: ['sess-new-1', 'sess-new-2'],
            created_count: 2,
            reused_count: 0,
            skipped_count: 0,
            failed_count: 0,
            documents: [
              {
                batch_document_id: 'bd-send-1',
                document_id: 'doc-send-1',
                status: 'created',
                review_session_ids: ['sess-new-1'],
                adapter_keys: ['gene'],
              },
              {
                batch_document_id: 'bd-send-2',
                document_id: 'doc-send-2',
                status: 'created',
                review_session_ids: ['sess-new-2'],
                adapter_keys: ['gene'],
              },
            ],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Subset Files Flow'))
      fireEvent.click(await screen.findByRole('button', { name: 'Send to Review & Curate (2)' }))

      await waitFor(() => {
        expect(handoffCalls).toEqual([{ document_ids: ['doc-send-1', 'doc-send-2'] }])
      })
      expect(await screen.findByRole('button', { name: 'Open Review & Curate Queue (3) →' })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Send to Review & Curate \(/ })).not.toBeInTheDocument()
    })

    it('sends only the displayed single sendable document from the running-batch toolbar while keeping toolbar progress and summary state', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      let resolveHandoff!: (value: Response) => void
      const handoffPromise = new Promise<Response>((resolve) => {
        resolveHandoff = resolve
      })
      const runningBatch = {
        id: 'batch-running-toolbar-send',
        flow_id: 'flow-files',
        flow_name: 'Running Toolbar Flow',
        status: 'running',
        total_documents: 2,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [runningBatch] }))
        }
        if (url === '/api/batches/batch-running-toolbar-send') {
          return Promise.resolve(jsonResponse({
            ...runningBatch,
            documents: [
              {
                id: 'bd-r1',
                document_id: 'doc-r1',
                document_title: 'Completed paper',
                position: 0,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 'r1.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-1', candidate_count: 2 }],
              },
              {
                id: 'bd-r2',
                document_id: 'doc-r2',
                document_title: 'Still processing paper',
                position: 1,
                status: 'processing',
                result_files: [],
                review_session_ids: [],
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-running-toolbar-send/curation-sessions' && init?.method === 'POST') {
          handoffCalls.push(JSON.parse(String(init.body)))
          return handoffPromise
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByRole('button', { name: 'Send to Review & Curate (1)' }))

      await waitFor(() => {
        expect(handoffCalls).toEqual([{ document_ids: ['doc-r1'] }])
      })
      // Toolbar shows batch-level progress spinner; row action stays disabled without switching to row "Sending…"
      expect(screen.getByRole('button', { name: 'Sending to Review & Curate…' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Send to Review & Curate' })).toBeDisabled()
      expect(screen.queryByRole('button', { name: 'Sending…' })).not.toBeInTheDocument()

      resolveHandoff(jsonResponse({
        batch_id: 'batch-running-toolbar-send',
        flow_run_id: 'batch-running-toolbar-send',
        prepared_session_ids: [],
        created_count: 0,
        reused_count: 0,
        skipped_count: 1,
        failed_count: 0,
        documents: [{
          batch_document_id: 'bd-r1',
          document_id: 'doc-r1',
          status: 'skipped',
          review_session_ids: [],
          adapter_keys: [],
          reason: 'No extracted records available for Review & Curate',
        }],
      }))

      expect(await screen.findByTestId('batch-curation-send-summary-alert')).toHaveTextContent(
        '1 skipped (no extracted records) — see row details',
      )
      expect(screen.getByTestId('batch-doc-curation-notice-doc-r1')).toHaveTextContent(
        'Skipped for Review & Curate: No extracted records available for Review & Curate',
      )
      expect(screen.getByRole('button', { name: 'Send to Review & Curate (1)' })).not.toBeDisabled()
    })

    it('surfaces inline row notice and summary alert when a 1-paper toolbar send returns 409 for a removed file', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      const removedFileBatch = {
        id: 'batch-toolbar-409',
        flow_id: 'flow-files',
        flow_name: 'Removed File Toolbar Flow',
        status: 'completed',
        total_documents: 3,
        completed_documents: 3,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [removedFileBatch] }))
        }
        if (url === '/api/batches/batch-toolbar-409') {
          return Promise.resolve(jsonResponse({
            ...removedFileBatch,
            documents: [
              {
                id: 'bd-ready',
                document_id: 'doc-ready',
                document_title: 'Ready paper',
                position: 0,
                status: 'completed',
                result_files: [],
                review_session_ids: ['sess-ready'],
                adapter_keys: ['gene'],
              },
              {
                id: 'bd-removed',
                document_id: 'doc-removed',
                document_title: 'Removed file paper',
                position: 1,
                status: 'completed',
                result_files: [{ file_id: 'f1', filename: 'removed.tsv', download_url: '/api/files/f1/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-1', candidate_count: 1 }],
              },
              {
                id: 'bd-empty',
                document_id: 'doc-empty',
                document_title: 'Empty paper',
                position: 2,
                status: 'completed',
                result_files: [],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-2', candidate_count: 0 }],
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-toolbar-409/curation-sessions' && init?.method === 'POST') {
          handoffCalls.push(JSON.parse(String(init.body)))
          return Promise.resolve(new Response(
            JSON.stringify({ detail: { error: 'result_quotes_removed_file' } }),
            { status: 409, headers: { 'Content-Type': 'application/json' } },
          ))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Removed File Toolbar Flow'))
      fireEvent.click(await screen.findByRole('button', { name: 'Send to Review & Curate (1)' }))

      await waitFor(() => {
        expect(handoffCalls).toEqual([{ document_ids: ['doc-removed'] }])
      })
      expect(await screen.findByTestId('batch-doc-curation-notice-doc-removed')).toHaveTextContent(
        `Could not send to Review & Curate: ${LIBRARY_REMOVE_TEXT.reviewAndCurateAfterRemoval}`,
      )
      expect(screen.getByTestId('batch-curation-send-summary-alert')).toHaveTextContent(
        '1 ready in Review & Curate · 1 failed — see row details',
      )
      expect(screen.getByRole('button', { name: 'Send to Review & Curate (1)' })).not.toBeDisabled()
    })

    it('disables the toolbar send button while a row handoff is in flight and sends only remaining papers afterward', async () => {
      const handoffCalls: Array<Record<string, unknown>> = []
      let resolveRowHandoff!: (value: Response) => void
      const rowHandoffPromise = new Promise<Response>((resolve) => {
        resolveRowHandoff = resolve
      })
      const twoPaperBatch = {
        id: 'batch-row-vs-toolbar',
        flow_id: 'flow-files',
        flow_name: 'Row Vs Toolbar Flow',
        status: 'completed',
        total_documents: 2,
        completed_documents: 2,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [twoPaperBatch] }))
        }
        if (url === '/api/batches/batch-row-vs-toolbar') {
          return Promise.resolve(jsonResponse({
            ...twoPaperBatch,
            documents: [
              {
                id: 'bd-a',
                document_id: 'doc-a',
                document_title: 'Paper A',
                position: 0,
                status: 'completed',
                result_files: [{ file_id: 'fa', filename: 'a.tsv', download_url: '/api/files/fa/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-a', candidate_count: 2 }],
              },
              {
                id: 'bd-b',
                document_id: 'doc-b',
                document_title: 'Paper B',
                position: 1,
                status: 'completed',
                result_files: [{ file_id: 'fb', filename: 'b.tsv', download_url: '/api/files/fb/download' }],
                review_session_ids: [],
                extraction_result_refs: [{ extraction_result_id: 'er-b', candidate_count: 2 }],
              },
            ],
          }))
        }
        if (url === '/api/batches/batch-row-vs-toolbar/curation-sessions' && init?.method === 'POST') {
          const parsed = JSON.parse(String(init.body)) as { document_ids?: string[] }
          handoffCalls.push(parsed)
          if (parsed.document_ids?.length === 1 && parsed.document_ids[0] === 'doc-a') {
            return rowHandoffPromise
          }
          return Promise.resolve(jsonResponse({
            batch_id: 'batch-row-vs-toolbar',
            flow_run_id: 'batch-row-vs-toolbar',
            prepared_session_ids: ['sess-b'],
            created_count: 1,
            reused_count: 0,
            skipped_count: 0,
            failed_count: 0,
            documents: [{
              batch_document_id: 'bd-b',
              document_id: 'doc-b',
              status: 'created',
              review_session_ids: ['sess-b'],
              adapter_keys: ['gene'],
            }],
          }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Row Vs Toolbar Flow'))
      const rowButtons = await screen.findAllByRole('button', { name: 'Send to Review & Curate' })
      expect(rowButtons).toHaveLength(2)

      fireEvent.click(rowButtons[0])
      await waitFor(() => {
        expect(handoffCalls).toEqual([{ document_ids: ['doc-a'] }])
      })
      expect(screen.getByRole('button', { name: 'Sending…' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Send to Review & Curate (2)' })).toBeDisabled()

      resolveRowHandoff(jsonResponse({
        batch_id: 'batch-row-vs-toolbar',
        flow_run_id: 'batch-row-vs-toolbar',
        prepared_session_ids: ['sess-a'],
        created_count: 1,
        reused_count: 0,
        skipped_count: 0,
        failed_count: 0,
        documents: [{
          batch_document_id: 'bd-a',
          document_id: 'doc-a',
          status: 'created',
          review_session_ids: ['sess-a'],
          adapter_keys: ['gene'],
        }],
      }))

      const remainingToolbarButton = await screen.findByRole('button', { name: 'Send to Review & Curate (1)' })
      await waitFor(() => {
        expect(remainingToolbarButton).not.toBeDisabled()
      })
      fireEvent.click(remainingToolbarButton)

      await waitFor(() => {
        expect(handoffCalls).toEqual([
          { document_ids: ['doc-a'] },
          { document_ids: ['doc-b'] },
        ])
      })
      expect(await screen.findByRole('button', { name: 'Open Review & Curate Queue (2) →' })).toBeInTheDocument()
    })

    it('ignores a delayed auto-resume response after selecting a recent batch and keeps handoff controls responsive', async () => {
      let resolveAutoResume!: (value: Response) => void
      const autoResumePromise = new Promise<Response>((resolve) => {
        resolveAutoResume = resolve
      })
      let resolveHandoff!: (value: Response) => void
      const handoffPromise = new Promise<Response>((resolve) => {
        resolveHandoff = resolve
      })
      const runningBatch = {
        id: 'batch-slow-resume',
        flow_id: 'flow-run',
        flow_name: 'Slow Running Flow',
        status: 'running',
        total_documents: 1,
        completed_documents: 0,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:01:00Z',
      }
      const completedBatch = {
        id: 'batch-selected-completed',
        flow_id: 'flow-done',
        flow_name: 'Selected Completed Flow',
        status: 'completed',
        total_documents: 1,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches' || url === '/api/batches?status=active') {
          return Promise.resolve(jsonResponse({ batches: [runningBatch, completedBatch] }))
        }
        if (url === '/api/batches/batch-slow-resume') {
          return autoResumePromise
        }
        if (url === '/api/batches/batch-selected-completed') {
          return Promise.resolve(jsonResponse({
            ...completedBatch,
            documents: [{
              id: 'bd-done',
              document_id: 'doc-done',
              document_title: 'Completed paper',
              position: 0,
              status: 'completed',
              result_files: [{ file_id: 'f1', filename: 'done.tsv', download_url: '/api/files/f1/download' }],
              review_session_ids: [],
              extraction_result_refs: [{ extraction_result_id: 'er-done', candidate_count: 2 }],
            }],
          }))
        }
        if (url === '/api/batches/batch-selected-completed/curation-sessions' && init?.method === 'POST') {
          return handoffPromise
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Selected Completed Flow'))
      fireEvent.click(await screen.findByRole('button', { name: 'Send to Review & Curate (1)' }))
      expect(screen.getByRole('button', { name: 'Sending to Review & Curate…' })).toBeDisabled()

      // Delayed auto-resume resolves while the explicit batch handoff is still in flight; it must be ignored.
      await act(async () => {
        resolveAutoResume(jsonResponse({
          ...runningBatch,
          documents: [{
            id: 'bd-run',
            document_id: 'doc-run',
            document_title: 'Running paper',
            position: 0,
            status: 'completed',
            result_files: [],
            review_session_ids: [],
            extraction_result_refs: [{ extraction_result_id: 'er-run', candidate_count: 1 }],
          }],
        }))
      })

      expect(screen.getByText('Completed paper')).toBeInTheDocument()
      expect(screen.queryByText('Running paper')).not.toBeInTheDocument()

      await act(async () => {
        resolveHandoff(jsonResponse({
          batch_id: 'batch-selected-completed',
          flow_run_id: 'batch-selected-completed',
          prepared_session_ids: ['sess-done'],
          created_count: 1,
          reused_count: 0,
          skipped_count: 0,
          failed_count: 0,
          documents: [{
            batch_document_id: 'bd-done',
            document_id: 'doc-done',
            status: 'created',
            review_session_ids: ['sess-done'],
            adapter_keys: ['gene'],
          }],
        }))
      })

      expect(await screen.findByRole('button', { name: 'Open Review & Curate Queue (1) →' })).toBeInTheDocument()
    })

    it('does not let a delayed active-batch list abort an explicit recent-batch selection', async () => {
      let resolveActiveList!: (value: Response) => void
      const activeListPromise = new Promise<Response>((resolve) => {
        resolveActiveList = resolve
      })
      let resolveCompletedDetail!: (value: Response) => void
      const completedDetailPromise = new Promise<Response>((resolve) => {
        resolveCompletedDetail = resolve
      })
      let runningDetailFetchCount = 0
      const runningBatch = {
        id: 'batch-delayed-active',
        flow_id: 'flow-run',
        flow_name: 'Delayed Active Flow',
        status: 'running',
        total_documents: 1,
        completed_documents: 0,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:01:00Z',
      }
      const completedBatch = {
        id: 'batch-manual-pick',
        flow_id: 'flow-pick',
        flow_name: 'Manual Pick Flow',
        status: 'completed',
        total_documents: 1,
        completed_documents: 1,
        failed_documents: 0,
        skipped_documents: 0,
        review_pending_documents: 0,
        review_exhausted_documents: 0,
        interrupted_documents: 0,
        created_at: '2026-12-08T00:00:00Z',
      }

      mockFetch.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
        }
        if (url === '/api/batches') {
          return Promise.resolve(jsonResponse({ batches: [completedBatch] }))
        }
        if (url === '/api/batches?status=active') {
          return activeListPromise
        }
        if (url === '/api/batches/batch-manual-pick') {
          return new Promise<Response>((resolve, reject) => {
            init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
            completedDetailPromise.then(resolve, reject)
          })
        }
        if (url === '/api/batches/batch-delayed-active') {
          runningDetailFetchCount += 1
          return Promise.resolve(jsonResponse({ ...runningBatch, documents: [] }))
        }
        return Promise.reject(new Error(`Unexpected fetch: ${url}`))
      })

      renderPage()
      fireEvent.click(await screen.findByText('Manual Pick Flow'))

      // Active-batch list resolves AFTER user clicked Manual Pick Flow, BEFORE Manual Pick Flow details return.
      await act(async () => {
        resolveActiveList(jsonResponse({ batches: [runningBatch] }))
      })
      expect(runningDetailFetchCount).toBe(0)

      await act(async () => {
        resolveCompletedDetail(jsonResponse({
          ...completedBatch,
          documents: [{
            id: 'bd-pick',
            document_id: 'doc-pick',
            document_title: 'Manually picked paper',
            position: 0,
            status: 'completed',
            result_files: [{ file_id: 'f1', filename: 'pick.tsv', download_url: '/api/files/f1/download' }],
            review_session_ids: [],
            extraction_result_refs: [{ extraction_result_id: 'er-pick', candidate_count: 1 }],
          }],
        }))
      })

      expect(await screen.findByText('Manually picked paper')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Send to Review & Curate (1)' })).toBeInTheDocument()
    })
  })
})
