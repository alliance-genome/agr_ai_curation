import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ThemeProvider, createTheme } from '@mui/material/styles'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation, useParams } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  CurationInventoryReturnState,
  CurationQueueNavigationRequest,
  CurationQueueNavigationState,
} from '../services/curationQueueNavigationService'
import type { CurationNextSessionResponse, CurationSessionFilters, CurationSessionSummary } from '../types'
import WorkspaceSessionNavigation from './WorkspaceSessionNavigation'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

const theme = createTheme()

const queueFilters: CurationSessionFilters = {
  statuses: ['in_progress'],
  adapter_keys: ['gene'],
  tags: [],
  flow_run_id: null,
  document_id: null,
  search: 'APOE',
  prepared_between: null,
  last_worked_between: null,
  saved_view_id: null,
}

const queueRequest: CurationQueueNavigationRequest = {
  filters: queueFilters,
  sort_by: 'prepared_at',
  sort_direction: 'desc',
}

function buildSessionSummary(sessionId: string): CurationSessionSummary {
  return {
    session_id: sessionId,
    status: 'in_progress',
    adapter: {
      adapter_key: 'gene',
      display_label: 'Gene Adapter',
      color_token: 'teal',
      metadata: {},
    },
    document: {
      document_id: `doc-${sessionId}`,
      files: [singleMainPdfFile({ documentId: `doc-${sessionId}` })],
      title: `Document ${sessionId}`,
      pmid: null,
      doi: null,
      citation_label: null,
      pdf_url: null,
      viewer_url: null,
      publication_year: 2026,
    },
    flow_run_id: null,
    progress: {
      total_candidates: 4,
      reviewed_candidates: 2,
      pending_candidates: 2,
      accepted_candidates: 1,
      rejected_candidates: 1,
      manual_candidates: 0,
    },
    validation: null,
    evidence: null,
    current_candidate_id: null,
    created_by: null,
    prepared_at: '2026-03-20T12:00:00Z',
    last_worked_at: '2026-03-21T12:00:00Z',
    notes: null,
    warnings: [],
    tags: [],
  }
}

function jsonResponse(payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      'Content-Type': 'application/json',
    },
  })
}

function LocationProbe() {
  const params = useParams()
  const location = useLocation()
  const queueState = location.state as CurationQueueNavigationState | null

  return (
    <>
      <div data-testid="location-path">{location.pathname}</div>
      <div data-testid="location-search">{location.search}</div>
      <div data-testid="location-session">{params.sessionId}</div>
      <div data-testid="location-state">{JSON.stringify(queueState)}</div>
    </>
  )
}

function renderNavigation(props?: {
  currentSessionId?: string
  queueRequest?: CurationQueueNavigationRequest | null
  inventoryReturn?: CurationInventoryReturnState | null
}) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  })

  const currentSessionId = props?.currentSessionId ?? 'session-2'
  const queueRequestProp = props && 'queueRequest' in props
    ? props.queueRequest
    : queueRequest

  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[`/curation/${currentSessionId}`]}>
          <Routes>
            <Route
              path="/curation/:sessionId"
              element={(
                <>
                  <WorkspaceSessionNavigation
                    currentSessionId={currentSessionId}
                    inventoryReturn={props?.inventoryReturn}
                    queueRequest={queueRequestProp}
                  />
                  <LocationProbe />
                </>
              )}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
}

describe('WorkspaceSessionNavigation', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), 'http://localhost')
      const direction = url.searchParams.get('direction')

      if (direction === 'previous') {
        const response: CurationNextSessionResponse = {
          session: buildSessionSummary('session-1'),
          queue_context: {
            filters: queueFilters,
            sort_by: 'prepared_at',
            sort_direction: 'desc',
            position: 1,
            total_sessions: 3,
            previous_session_id: null,
            next_session_id: 'session-2',
          },
        }

        return jsonResponse(response)
      }

      if (direction === 'next') {
        const response: CurationNextSessionResponse = {
          session: buildSessionSummary('session-3'),
          queue_context: {
            filters: queueFilters,
            sort_by: 'prepared_at',
            sort_direction: 'desc',
            position: 3,
            total_sessions: 3,
            previous_session_id: 'session-2',
            next_session_id: null,
          },
        }

        return jsonResponse(response)
      }

      throw new Error(`Unexpected request: ${url.pathname}${url.search}`)
    }))
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('loads adjacent sessions, shows compact queue position, and navigates to the next session', async () => {
    const user = userEvent.setup()
    renderNavigation()

    expect(await screen.findByText('2 / 3')).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Queue 2 of 3' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /next session/i }))

    await waitFor(() => {
      expect(screen.getByTestId('location-path')).toHaveTextContent('/curation/session-3')
    })

    expect(screen.getByTestId('location-state')).toHaveTextContent('"position":3')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"previous_session_id":"session-2"')
  })

  it('renders nothing and skips queue fetches when no queue context is available', () => {
    renderNavigation({ queueRequest: null })

    expect(screen.queryByTestId('workspace-queue-stepper')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /previous session/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /next session/i })).not.toBeInTheDocument()
    expect(vi.mocked(global.fetch)).not.toHaveBeenCalled()
  })

  it('preserves ?flow_run_id in the URL when stepping through a batch queue', async () => {
    const user = userEvent.setup()
    const batchFilters: CurationSessionFilters = {
      ...queueFilters,
      flow_run_id: 'batch-step-42',
    }

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), 'http://localhost')
      const direction = url.searchParams.get('direction')
      const response: CurationNextSessionResponse = {
        session: buildSessionSummary(direction === 'previous' ? 'session-1' : 'session-3'),
        queue_context: {
          filters: batchFilters,
          sort_by: 'prepared_at',
          sort_direction: 'desc',
          position: direction === 'previous' ? 1 : 3,
          total_sessions: 3,
          previous_session_id: direction === 'previous' ? null : 'session-2',
          next_session_id: direction === 'previous' ? 'session-2' : null,
        },
      }
      return jsonResponse(response)
    }))

    renderNavigation({
      queueRequest: {
        filters: batchFilters,
        sort_by: 'prepared_at',
        sort_direction: 'desc',
      },
    })

    expect(await screen.findByText('2 / 3')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /next session/i }))

    await waitFor(() => {
      expect(screen.getByTestId('location-path')).toHaveTextContent('/curation/session-3')
    })
    expect(screen.getByTestId('location-search')).toHaveTextContent('?flow_run_id=batch-step-42')
  })

  it('preserves inventoryReturn state when stepping to the next session', async () => {
    const user = userEvent.setup()
    const inventoryReturn = {
      href: '/curation?page=2&status=in_progress',
      scrollTop: 420,
      sessionId: 'session-2',
      expandedFlowRunId: null,
      flowRunPage: null,
    }

    renderNavigation({ inventoryReturn })

    expect(await screen.findByText('2 / 3')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /next session/i }))

    await waitFor(() => {
      expect(screen.getByTestId('location-path')).toHaveTextContent('/curation/session-3')
    })
    expect(screen.getByTestId('location-state')).toHaveTextContent('"href":"/curation?page=2&status=in_progress"')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"scrollTop":420')
  })
})
