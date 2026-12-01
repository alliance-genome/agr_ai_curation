import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import BatchPage, { mapBatchDocument, readBatchSetAside, requireBatchResultFiles } from './BatchPage'
import { DEFAULT_FLOW_LIST_PAGE_SIZE } from '@/services/agentStudioService'
import { buildBatchAuditStorageKey } from '@/lib/aiCurationLocalCache'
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
  default: ({ initialEvents }: { initialEvents: Array<{ id: string; type: string; details: { message?: string } }> }) => (
    <div data-testid="audit-panel">
      {initialEvents
        .filter((event) => event.type === 'DOMAIN_WARNING')
        .map((event) => <div key={event.id} data-testid="audit-warning">{event.details.message}</div>)}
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

function jsonResponse(payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      'Content-Type': 'application/json',
    },
  })
}

function renderPage() {
  return render(
    <MemoryRouter
      initialEntries={[
        {
          pathname: '/batch',
          state: {
            selectedDocumentIds: ['doc-1'],
            selectedDocuments: [{ id: 'doc-1', title: 'Alpha paper' }],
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
  total_documents: 1, completed_documents: 0, failed_documents: 0, review_pending_documents: 0,
  review_exhausted_documents: 0, interrupted_documents: 0, created_at: '2026-04-03T00:00:00Z',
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
        failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
      },
      message: 'BATCH_STATUS event omitted or corrupted the canonical completed_documents field',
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
        failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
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
      expect(screen.getByText('Batch Complete')).toBeInTheDocument()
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
      expect(screen.getByText('Batch Complete')).toBeInTheDocument()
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

    fireEvent.click(await screen.findByRole('button', { name: 'Review & Curate' }))
    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(expect.objectContaining({
        sessionId: 'review-gene',
        documentId: 'doc-1',
        flowRunId: 'flow-run-1',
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
      if ((url === '/api/batches' || url === '/api/batches?status=active')) {
        return Promise.resolve(jsonResponse({ batches: [{
          id: 'batch-empty', flow_id: 'flow-1', flow_name: 'Empty extraction flow', status,
          total_documents: 1, completed_documents: mode === 'history' ? 1 : 0,
          failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0, created_at: '2026-04-03T00:00:00Z',
        }] }))
      }
      if (url === '/api/batches/batch-empty') {
        return Promise.resolve(jsonResponse({
          id: 'batch-empty', flow_id: 'flow-1', status, total_documents: 1,
          completed_documents: mode === 'history' ? 1 : 0, failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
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
        failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0, partial_documents: 0, total_documents: 1,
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
      completed_documents: 0, failed_documents: 0,
      review_pending_documents: Number(status === 'review_pending'),
      review_exhausted_documents: Number(status === 'review_exhausted'),
      interrupted_documents: Number(status === 'interrupted'),
    }
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.startsWith('/api/flows?')) return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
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
                failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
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
    await screen.findByText('Batch Complete')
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
    fireEvent.click(screen.getByText('Batch Complete'))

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
        total_documents: 3, completed_documents: 3, failed_documents: 0,
        review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
        created_at: '2026-11-19T00:00:00Z',
      }
      mockFetch.mockImplementation((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        if (url.startsWith('/api/flows?')) {
          return Promise.resolve(jsonResponse({ flows: [], total: 0, page: 1, page_size: DEFAULT_FLOW_LIST_PAGE_SIZE }))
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
      await screen.findByText('Batch Complete')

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
      await screen.findByText('Batch Complete')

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
      await screen.findByText('Batch Complete')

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
        const batch = {
          id: 'batch-live', flow_id: 'flow-1', flow_name: 'Reagent table', status: 'running', total_documents: 1,
          completed_documents: 0, failed_documents: 0, review_pending_documents: 0, review_exhausted_documents: 0,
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
      stream.emit({
        type: 'DOCUMENT_STATUS', batch_id: 'batch-live', document_id: 'doc-1', batch_document_id: 'bd-1',
        position: 0, status: 'completed', result_files: [resultFile('alpha')],
        review_details: { set_aside: setAside(1, 1, 0) },
      })
      stream.emit({
        type: 'BATCH_COMPLETE', status: 'completed', completed_documents: 1, failed_documents: 0,
        review_pending_documents: 0, review_exhausted_documents: 0, interrupted_documents: 0,
        partial_documents: 0, total_documents: 1,
      })

      expect(await screen.findByTestId('audit-warning'))
        .toHaveTextContent('Document 1: 1 record set aside by review, not in the file')
      expect(await screen.findByText('Finished, 1 record set aside, not in the file')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '1 record set aside' })).toBeInTheDocument()
      expect(screen.queryByText(/set aside in \d+ papers/)).not.toBeInTheDocument()
    })

    it('reads a set-aside summary only for completed papers and rejects a corrupted one', () => {
      expect(readBatchSetAside('review_pending', { episode_id: 'retained' }, 'doc-1')).toBeNull()
      expect(readBatchSetAside('completed', null, 'doc-1')).toBeNull()
      expect(readBatchSetAside('completed', { set_aside: setAside(1, 1, 0) }, 'doc-1')).toEqual(setAside(1, 1, 0))
      expect(() => readBatchSetAside('completed', { set_aside: { count: 'one' } }, 'doc-1'))
        .toThrow('Batch document doc-1 has a corrupted set-aside summary')
    })
  })
})
