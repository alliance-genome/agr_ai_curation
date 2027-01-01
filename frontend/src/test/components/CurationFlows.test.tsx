import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'

import CurationFlows, { mapFlowFinishedEvent } from '../../components/RightPanel/Tools/CurationFlows'
import type { SSEEvent } from '../../hooks/useChatStream'
import { notifyFlowListInvalidated } from '@/features/flows/flowListInvalidation'

vi.mock('@/services/flowShortcutService', () => ({
  getFlowShortcuts: vi.fn(async () => ({ flow_ids: null, revision: 0 })),
  saveFlowShortcuts: vi.fn(async (flow_ids: string[], revision: number) => ({ flow_ids, revision: revision + 1 })),
}))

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

const mockFetch = vi.fn()
global.fetch = mockFetch

const mockCreateObjectURL = vi.fn(() => 'blob:flow-evidence')
const mockRevokeObjectURL = vi.fn()
global.URL.createObjectURL = mockCreateObjectURL
global.URL.revokeObjectURL = mockRevokeObjectURL

function flowListResponse(
  flows: Array<{
    id: string
    visibility?: 'private' | 'project'
    project_id?: string | null
    shared_at?: string | null
    is_owner?: boolean
    user_id: number
    name: string
    description: string | null
    step_count: number
    execution_count: number
    last_executed_at: string | null
    created_at: string
    updated_at: string
  }> = [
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
) {
  return new Response(
    JSON.stringify({
      flows: flows.map((flow) => ({ visibility: 'private', project_id: null, shared_at: null, is_owner: true, ...flow })),
      total: flows.length,
      page: 1,
      page_size: 50,
    }),
    {
      status: 200,
      headers: {
        'Content-Type': 'application/json',
      },
    },
  )
}

function completedRunEvent(overrides: Partial<SSEEvent> = {}): SSEEvent {
  return {
    type: 'FLOW_FINISHED',
    session_id: 'session-123',
    flow_id: 'flow-1',
    flow_name: 'Evidence Flow',
    flow_run_id: 'flow-run-123',
    document_id: 'document-123',
    origin_session_id: 'session-123',
    adapter_keys: ['gene'],
    extraction_result_ids: ['extract-1'],
    extraction_result_refs: [{
      result_ref: 'extraction-result:extract-1',
      extraction_result_id: 'extract-1',
      adapter_key: 'gene',
      candidate_count: 20,
    }],
    review_session_ids: ['curation-session-1'],
    status: 'completed',
    total_evidence_records: 4,
    ...overrides,
  }
}

const renderComponent = (sseEvents: SSEEvent[]) => render(
  <MemoryRouter>
    <CurationFlows
      sessionId="session-123"
      sseEvents={sseEvents}
      onExecuteFlow={vi.fn(async () => {})}
      isExecuting={false}
    />
  </MemoryRouter>,
)

describe('CurationFlows', () => {
  const originalCreateElement = document.createElement.bind(document)
  let mockLink: HTMLAnchorElement

  beforeEach(() => {
    vi.clearAllMocks()
    openCurationWorkspaceMock.mockResolvedValue('curation-session-1')
    mockFetch.mockResolvedValue(flowListResponse())

    mockLink = originalCreateElement('a')
    vi.spyOn(mockLink, 'click').mockImplementation(() => {})
    vi.spyOn(document, 'createElement').mockImplementation(((tagName: string) => {
      if (tagName.toLowerCase() === 'a') {
        return mockLink
      }
      return originalCreateElement(tagName)
    }) as typeof document.createElement)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders the latest completed flow run surface from shared SSE events', async () => {
    renderComponent([completedRunEvent()])

    await waitFor(() => {
      expect(mockFetch).toHaveBeenCalledWith('/api/flows?page=1&page_size=50', {
        credentials: 'include',
      })
    })

    expect(screen.getByText('Latest flow run')).toBeInTheDocument()
    expect(screen.getAllByText('Evidence Flow').length).toBeGreaterThan(0)
    expect(screen.getByText(/4 evidence records ready/i)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Review & Curate/i })).toBeEnabled()
    expect(screen.getByRole('button', { name: /Export Evidence/i })).toBeEnabled()
  }, 15000) // SSE-driven completion cards can render late when the suite is already CPU-bound.

  it('reuses the curation workspace launcher for the completion card', async () => {
    const user = userEvent.setup()

    renderComponent([completedRunEvent()])

    const reviewButton = await screen.findByRole('button', { name: /Review & Curate/i })
    await user.click(reviewButton)

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          documentId: 'document-123',
          flowRunId: 'flow-run-123',
          originSessionId: 'session-123',
          adapterKeys: ['gene'],
          sessionId: 'curation-session-1',
          navigate: expect.any(Function),
        }),
      )
    })
  })

  it.each([
    ['review_pending', 'Review pending'],
    ['review_exhausted', 'Review limit reached'],
    ['interrupted', 'Interrupted'],
    ['failed', 'Failed'],
  ])('opens the saved extraction after a %s review and keeps export disabled', async (status, label) => {
    const user = userEvent.setup()
    const reason = 'The extraction review could not finish.'
    renderComponent([completedRunEvent({
      status,
      review_session_ids: [],
      review_details: { result_ref: 'extraction-result:extract-1' },
      ...(status === 'failed' ? { failure_reason: reason } : { review_reason: reason }),
    })])
    expect(await screen.findByText(label)).toBeInTheDocument()
    expect(screen.getByText(reason)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Export Evidence/i })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: /Review saved extraction/i }))
    expect(openCurationWorkspaceMock).toHaveBeenCalledWith(expect.objectContaining({
      documentId: 'document-123', flowRunId: 'flow-run-123', originSessionId: 'session-123',
      adapterKeys: ['gene'], sessionId: undefined,
    }))
  })

  it('formats snake_case review stop reasons and keeps disabled Review button text compact', async () => {
    renderComponent([completedRunEvent({
      status: 'review_pending',
      review_reason: 'reviewer_stalled',
      review_session_ids: [],
      extraction_result_ids: [],
      extraction_result_refs: [],
    })])

    expect(await screen.findByText('Review pending')).toBeInTheDocument()
    expect(
      screen.getByText('Validation review paused because the reviewer stalled before finishing.'),
    ).toBeInTheDocument()
    expect(screen.queryByText('reviewer_stalled')).not.toBeInTheDocument()

    const reviewButton = screen.getByRole('button', {
      name: /Review & Curate unavailable: This run does not include complete, unambiguous extraction scope\./i,
    })
    expect(reviewButton).toBeDisabled()
    expect(reviewButton).toHaveTextContent(/^Review & Curate$/)
    expect(screen.getByRole('alert')).toHaveTextContent(/complete, unambiguous extraction scope/i)
  })

  it.each([
    [
      'followup_rounds_exhausted',
      'Validation review reached its maximum number of follow-up rounds before finishing.',
    ],
    [
      'followup_turns_exhausted',
      'Targeted extraction follow-up reached its turn limit before finishing.',
    ],
    [
      'repeated_tool_call_limit',
      'Validation review paused after repeating the same unsuccessful review action.',
    ],
  ])('renders plain-language curator copy for %s', async (code, expectedCopy) => {
    renderComponent([completedRunEvent({
      status: 'review_exhausted',
      review_reason: code,
      review_session_ids: [],
      review_details: { result_ref: 'extraction-result:extract-1' },
    })])

    expect(await screen.findByText('Review limit reached')).toBeInTheDocument()
    expect(screen.getByText(expectedCopy)).toBeInTheDocument()
    expect(screen.queryByText(code)).not.toBeInTheDocument()
  })

  it('formats unknown snake_case stop codes into readable sentence case', async () => {
    renderComponent([completedRunEvent({
      status: 'failed',
      failure_reason: 'custom_stop_reason',
      review_session_ids: [],
      extraction_result_ids: [],
      extraction_result_refs: [],
    })])

    expect(await screen.findByText('Custom stop reason.')).toBeInTheDocument()
    expect(screen.queryByText('custom_stop_reason')).not.toBeInTheDocument()
  })

  it.each([
    { extraction_result_ids: [], extraction_result_refs: [] },
    { extraction_result_ids: ['extract-1', 'extract-2'] },
    { review_details: { result_ref: 'extraction-result:other' } },
    { review_session_ids: ['unfinished-session'] },
    { extraction_result_refs: [{
      extraction_result_id: 'extract-1', result_ref: 'extraction-result:extract-1', adapter_key: 'gene', candidate_count: 0,
    }] },
    { origin_session_id: undefined },
  ])('keeps incomplete reviews without an unambiguous source closed', async (overrides) => {
    renderComponent([completedRunEvent({
      status: 'failed',
      review_session_ids: [],
      review_details: { result_ref: 'extraction-result:extract-1' },
      ...overrides,
    })])
    expect(await screen.findByRole('button', { name: /Review/i })).toBeDisabled()
    expect(screen.getByRole('button', { name: /Export Evidence/i })).toBeDisabled()
  })

  it('bootstraps review for a completed extraction-only flow with durable scope', async () => {
    const user = userEvent.setup()

    // Regression guard for curator feedback c6d51567: extraction-only flows have
    // zero review_session_ids by design, but their persisted extraction ref is
    // sufficient to prepare the session through the scoped bootstrap endpoint.
    renderComponent([completedRunEvent({ review_session_ids: [] })])

    const reviewButton = await screen.findByRole('button', { name: /Review & Curate/i })
    expect(reviewButton).toBeEnabled()
    await user.click(reviewButton)

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({
          documentId: 'document-123',
          flowRunId: 'flow-run-123',
          originSessionId: 'session-123',
          adapterKeys: ['gene'],
          sessionId: undefined,
        }),
      )
    })
  })

  it('keeps zero-session review disabled when the extraction ref is not curatable', async () => {
    // Keep this negative case beside the c6d51567 regression test: an empty
    // extraction must never gain bootstrap eligibility merely because a flow completed.
    renderComponent([completedRunEvent({
      review_session_ids: [],
      extraction_result_ids: [],
      extraction_result_refs: [],
    })])

    const reviewButton = await screen.findByRole('button', { name: /Review & Curate/i })
    expect(reviewButton).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(/complete, unambiguous extraction scope/i)
    expect(openCurationWorkspaceMock).not.toHaveBeenCalled()
  })

  it('preserves extraction identities and offers each authoritative session for multi-adapter runs', async () => {
    const user = userEvent.setup()
    const extractionResultRefs = [
      { result_ref: 'extraction-result:extract-gene', extraction_result_id: 'extract-gene', adapter_key: 'gene' },
      { result_ref: 'extraction-result:extract-allele', extraction_result_id: 'extract-allele', adapter_key: 'allele' },
    ]

    renderComponent([completedRunEvent({
      adapter_keys: ['gene', 'allele'],
      extraction_result_ids: ['extract-gene', 'extract-allele'],
      extraction_result_refs: extractionResultRefs,
      review_session_ids: ['review-gene', 'review-allele'],
    })])

    await user.click(await screen.findByRole('button', { name: /Review & Curate/i }))
    expect(await screen.findByRole('button', { name: /gene — review-gene/i })).toBeInTheDocument()
    const alleleChoice = screen.getByRole('button', { name: /allele — review-allele/i })
    await user.click(alleleChoice)

    await waitFor(() => {
      expect(openCurationWorkspaceMock).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: 'review-allele' }),
      )
    })
    expect(mapFlowFinishedEvent(completedRunEvent({
      extraction_result_ids: ['extract-gene', 'extract-allele'],
      extraction_result_refs: extractionResultRefs,
      review_session_ids: ['review-gene', 'review-allele'],
    }), 'session-123')).toEqual(expect.objectContaining({
      extractionResultIds: ['extract-gene', 'extract-allele'],
      extractionResultRefs,
      reviewSessionIds: ['review-gene', 'review-allele'],
    }))
  })

  it('does not reconstruct a review session when authoritative IDs are missing', async () => {
    const incompleteEvent = completedRunEvent({
      document_id: undefined,
      origin_session_id: undefined,
    })
    delete incompleteEvent.review_session_ids
    renderComponent([incompleteEvent])

    const reviewButton = await screen.findByRole('button', { name: /Review & Curate/i })
    expect(reviewButton).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(/complete, unambiguous extraction scope/i)
    expect(openCurationWorkspaceMock).not.toHaveBeenCalled()
  })

  it('downloads evidence export from the flow evidence endpoint', async () => {
    const user = userEvent.setup()

    mockFetch
      .mockResolvedValueOnce(flowListResponse())
      .mockResolvedValueOnce(
        new Response('evidence_record_id,entity\nrecord-1,gene-1\n', {
          status: 200,
          headers: {
            'Content-Type': 'text/csv',
            'Content-Disposition': 'attachment; filename="flow-flow-run-123-evidence.csv"',
          },
        }),
      )

    renderComponent([completedRunEvent()])

    const exportButton = await screen.findByRole('button', { name: /Export Evidence/i })
    await user.click(exportButton)
    await user.click(await screen.findByRole('menuitem', { name: /Download CSV/i }))

    await waitFor(() => {
      expect(mockFetch).toHaveBeenCalledWith(
        '/api/flows/runs/flow-run-123/evidence/export?format=csv',
        { credentials: 'include' },
      )
    })

    expect(mockLink.download).toBe('flow-flow-run-123-evidence.csv')
    expect(mockLink.click).toHaveBeenCalled()
    expect(mockCreateObjectURL).toHaveBeenCalledTimes(1)
    expect(mockRevokeObjectURL).toHaveBeenCalledWith('blob:flow-evidence')
  })

  it('ignores malformed flow finished events that cannot drive completion state', async () => {
    renderComponent([
      completedRunEvent({ status: '' }),
      completedRunEvent({ flow_name: '' }),
      completedRunEvent({ total_evidence_records: 'not-a-number' as unknown as number }),
    ])

    await waitFor(() => {
      expect(mockFetch).toHaveBeenCalledWith('/api/flows?page=1&page_size=50', {
        credentials: 'include',
      })
    })

    expect(screen.queryByText('Latest flow run')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Export Evidence/i })).not.toBeInTheDocument()
  })

  it('shows the shared auth error when flow listing is unauthorized', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response(null, {
        status: 401,
      }),
    )

    renderComponent([])

    expect(await screen.findByText('Please log in to view your flows')).toBeInTheDocument()
  })

  it('surfaces unexpected flow list parsing errors without remapping them', async () => {
    const parseError = new SyntaxError('Unexpected token < in JSON at position 0')

    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => {
        throw parseError
      },
    })

    renderComponent([])

    expect(await screen.findByText(parseError.message)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    expect(screen.queryByText('Failed to connect to server')).not.toBeInTheDocument()
  })

  it('surfaces an error when the export response omits attachment filename', async () => {
    const user = userEvent.setup()

    mockFetch
      .mockResolvedValueOnce(flowListResponse())
      .mockResolvedValueOnce(
        new Response('evidence_record_id,entity\nrecord-1,gene-1\n', {
          status: 200,
          headers: {
            'Content-Type': 'text/csv',
          },
        }),
      )

    renderComponent([completedRunEvent()])

    const exportButton = await screen.findByRole('button', { name: /Export Evidence/i })
    await user.click(exportButton)
    await user.click(await screen.findByRole('menuitem', { name: /Download CSV/i }))

    await waitFor(() => {
      expect(screen.getByText('Download response is missing Content-Disposition header.')).toBeInTheDocument()
    })

    expect(mockLink.click).not.toHaveBeenCalled()
    expect(mockCreateObjectURL).not.toHaveBeenCalled()
    expect(mockRevokeObjectURL).not.toHaveBeenCalled()
  })

  it('refreshes the flow list when flow invalidation is broadcast', async () => {
    mockFetch
      .mockResolvedValueOnce(flowListResponse())
      .mockResolvedValueOnce(
        flowListResponse([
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
          {
            id: 'flow-2',
            user_id: 7,
            name: 'Fresh Flow',
            description: 'Saved from Agent Studio',
            step_count: 3,
            execution_count: 0,
            last_executed_at: null,
            created_at: '2026-04-03T01:00:00Z',
            updated_at: '2026-04-03T01:00:00Z',
          },
        ]),
      )

    renderComponent([])

    await screen.findByText(/Evidence Flow/)

    act(() => {
      notifyFlowListInvalidated({ flowId: 'flow-2', reason: 'created' })
    })

    await waitFor(() => {
      expect(mockFetch).toHaveBeenCalledTimes(2)
    })

    expect(await screen.findByText(/Fresh Flow/)).toBeInTheDocument()
  })
})

describe('project-shared flows in Home Tools', () => {
  beforeEach(() => mockFetch.mockReset())

  const shared = {
    id: 'shared-flow', user_id: 8, name: 'Teammate Flow', description: 'Shared extraction',
    visibility: 'project' as const, is_owner: false, project_id: 'project-a', shared_at: '2026-09-09',
    step_count: 1, execution_count: 0, last_executed_at: null,
    created_at: '2026-09-09', updated_at: '2026-09-09',
  }

  it('delegates teammate flow execution to the current chat context and hides delete', async () => {
    const user = userEvent.setup()
    mockFetch.mockResolvedValueOnce(flowListResponse([shared]))
    const execute = vi.fn().mockResolvedValue(undefined)
    render(<MemoryRouter><CurationFlows sessionId="teammate-session" sseEvents={[]} onExecuteFlow={execute} /></MemoryRouter>)
    await screen.findByText(/Teammate Flow/)
    expect(screen.getByText(/Shared · Owner #8/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete this flow' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Run' }))
    expect(execute).toHaveBeenCalledWith('shared-flow')
  })

  it('shows actionable run errors', async () => {
    const user = userEvent.setup()
    mockFetch.mockResolvedValueOnce(flowListResponse([shared]))
    const execute = vi.fn().mockRejectedValue(new Error('Referenced agent is unavailable to your group'))
    render(<MemoryRouter><CurationFlows sessionId="teammate-session" sseEvents={[]} onExecuteFlow={execute} /></MemoryRouter>)
    await user.click(await screen.findByRole('button', { name: 'Run' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Referenced agent is unavailable to your group')
  })

  it('selects a flow routed from Studio and waits for an explicit run', async () => {
    const execute = vi.fn()
    mockFetch.mockResolvedValueOnce(flowListResponse([]))
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ ...shared, flow_definition: { version: '1.1', nodes: [], edges: [], entry_node_id: 'node_0' } })))
    render(<MemoryRouter initialEntries={['/?flow=shared-flow']}><CurationFlows sessionId="my-session" sseEvents={[]} onExecuteFlow={execute} /></MemoryRouter>)
    expect(await screen.findByText(/Teammate Flow/)).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'View in Flow Builder' })).toBeVisible()
    expect(execute).not.toHaveBeenCalled()
    expect(mockFetch).toHaveBeenCalledWith('/api/flows/shared-flow')
  })

  it('does not present a flow revoked before the routed read', async () => {
    const user = userEvent.setup()
    const execute = vi.fn().mockResolvedValue(undefined)
    mockFetch.mockResolvedValueOnce(flowListResponse([
      shared,
      { ...shared, id: 'available-flow', name: 'Available Flow' },
    ]))
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Flow not found' }), { status: 404 }))
    render(<MemoryRouter initialEntries={['/?flow=shared-flow']}><CurationFlows sessionId="non-member-session" sseEvents={[]} onExecuteFlow={execute} /></MemoryRouter>)
    expect(await screen.findByText('Flow not found')).toBeInTheDocument()
    expect(screen.queryByText(/Teammate Flow/)).not.toBeInTheDocument()
    expect(screen.getByText(/Available Flow/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Run' }))
    expect(execute).toHaveBeenCalledWith('available-flow')
  })

  it('ignores a stale routed failure after a newer refresh succeeds', async () => {
    let resolveRead!: (response: Response) => void
    mockFetch.mockResolvedValueOnce(flowListResponse([]))
    mockFetch.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveRead = resolve }))
    render(<MemoryRouter initialEntries={['/?flow=shared-flow']}><CurationFlows sessionId="my-session" sseEvents={[]} onExecuteFlow={vi.fn()} /></MemoryRouter>)
    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith('/api/flows/shared-flow'))

    mockFetch.mockResolvedValueOnce(flowListResponse([shared]))
    mockFetch.mockResolvedValueOnce(new Response(JSON.stringify({ ...shared, flow_definition: { nodes: [] } })))
    act(() => notifyFlowListInvalidated({ flowId: 'shared-flow', reason: 'updated' }))
    expect(await screen.findByText(/Teammate Flow/)).toBeInTheDocument()

    await act(async () => {
      resolveRead(new Response(JSON.stringify({ detail: 'Stale access error' }), { status: 403 }))
    })
    expect(screen.queryByText('Stale access error')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run' })).toBeEnabled()
  })
})

it('hides an owned routed shortcut without deleting the saved flow', async () => {
  const user = userEvent.setup()
  mockFetch.mockReset()
  mockFetch.mockImplementation(async (input: string, options?: RequestInit) => {
    if (options?.method === 'DELETE') return new Response(null, { status: 204 })
    if (input === '/api/flows/flow-1') return new Response(JSON.stringify({
      id: 'flow-1', user_id: 7, name: 'Evidence Flow', is_owner: true, visibility: 'private',
      project_id: null, shared_at: null, execution_count: 0,
      flow_definition: { nodes: [], edges: [], entry_node_id: 'node_0', version: '1.1' },
    }))
    return flowListResponse([])
  })
  render(<MemoryRouter initialEntries={['/?flow=flow-1']}><CurationFlows sessionId="my-session" sseEvents={[]} onExecuteFlow={vi.fn()} /></MemoryRouter>)
  await user.click(await screen.findByRole('button', { name: 'Hide Evidence Flow' }))
  expect(await screen.findByText('Your flow list is empty')).toBeInTheDocument()
  expect(mockFetch.mock.calls.some(([, options]) => options?.method === 'DELETE')).toBe(false)
  expect(screen.getByRole('button', { name: 'Flows workspace' })).toBeEnabled()
})

describe('records set aside by the review (ALL-1561)', () => {
  beforeEach(() => {
    mockFetch.mockReset()
    mockFetch.mockImplementation(async () => flowListResponse())
  })

  const setAside = (leftOut: number, included: number, count = 1) => ({
    count,
    results: [{ extraction_result_id: 'extract-1', node_id: 'extract', episode_id: 'ep-1', count }],
    outputs: [{
      type: 'CHAT_OUTPUT_READY', formatter_node_id: 'chat-out', file_id: null, filename: null,
      included, left_out: leftOut,
    }],
    left_out_of_outputs: leftOut,
    included_in_outputs: included,
  })

  it('adds a notice strip that asks for nothing and opens the read-only viewer', async () => {
    const user = userEvent.setup()
    mockFetch.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/api/curation-workspace/flow-runs/flow-run-123/set-aside-records?document_id=document-123')) {
        return Promise.resolve(new Response(JSON.stringify({
          flow_run_id: 'flow-run-123', document_id: 'document-123', set_aside_count: 1,
          results: [{
            extraction_result_id: 'extract-1', node_id: 'extract', step: 1, agent_name: 'Gene extractor',
            review_fields_available: true, held_by_curator: false,
            records: [{
              extraction_result_id: 'extract-1', label: 'plim', review_status: 'set aside',
              review_reason: 'The gene is named only in a figure legend.',
              fields: [{ field_ref: 'object.gene', label: 'Gene', value: 'plim' }],
            }],
          }],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      }
      return Promise.resolve(flowListResponse())
    })

    renderComponent([completedRunEvent({ set_aside: setAside(1, 0) })])

    const strip = await screen.findByRole('region', { name: 'Records set aside by the review' })
    expect(within(strip).getByText('Finished, 1 record set aside, not in the file')).toBeInTheDocument()
    expect(within(strip).getByText('The AI review wants a person to look at it.')).toBeInTheDocument()
    expect(screen.getByText(/The review set aside 1 record\./)).toBeInTheDocument()
    expect(screen.getByText('Completed')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Review & Curate/i })).toBeEnabled()

    await user.click(within(strip).getByRole('button', { name: 'View set-aside record' }))
    const dialog = await screen.findByRole('dialog', { name: '1 record set aside' })
    expect(within(dialog).getByText('Flow: Evidence Flow')).toBeInTheDocument()
    expect(await within(dialog).findByText('The gene is named only in a figure legend.')).toBeInTheDocument()
  })

  it('words the strip for records already in the output', async () => {
    renderComponent([completedRunEvent({ set_aside: setAside(0, 2, 2) })])

    const strip = await screen.findByRole('region', { name: 'Records set aside by the review' })
    expect(within(strip).getByText('Finished, 2 records set aside by review')).toBeInTheDocument()
    expect(within(strip).getByText('They are in your file, marked "set aside".')).toBeInTheDocument()
    expect(within(strip).getByRole('button', { name: 'View set-aside records' })).toHaveTextContent(/^View$/)
  })

  it('shows no strip when the review set nothing aside', async () => {
    renderComponent([completedRunEvent()])

    expect(await screen.findByText('Latest flow run')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Records set aside by the review' })).not.toBeInTheDocument()
    expect(mapFlowFinishedEvent(completedRunEvent(), 'session-123')?.setAside).toBeNull()
  })

  it('treats a corrupted set-aside summary as a non-canonical event', () => {
    expect(mapFlowFinishedEvent(completedRunEvent({ set_aside: { count: 'one' } }), 'session-123')).toBeNull()
  })
})
