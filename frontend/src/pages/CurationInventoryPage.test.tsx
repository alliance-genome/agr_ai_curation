import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ThemeProvider } from '@mui/material/styles'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Link as RouterLink, MemoryRouter, Route, Routes, useLocation, useParams } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createAppTheme, type ThemeMode } from '@/theme'
import CurationInventoryPage from './CurationInventoryPage'
import {
  buildCurationInventoryBackState,
  clearCurationInventoryReturnSnapshot,
  readCurationQueueNavigationState,
  saveCurationInventoryReturnSnapshot,
} from '../features/curation/services/curationQueueNavigationService'
import type {
  CurationFlowRunListResponse,
  CurationFlowRunSessionsResponse,
  CurationSavedViewListResponse,
  CurationSessionListResponse,
  CurationSessionStatsResponse,
} from '../features/curation/types'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

function jsonResponse(payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      'Content-Type': 'application/json',
    },
  })
}

function deferredResponse(payload: unknown) {
  let resolve: ((response: Response) => void) | undefined

  const promise = new Promise<Response>((resolvePromise) => {
    resolve = resolvePromise
  })

  return {
    promise,
    resolve: () => resolve?.(jsonResponse(payload)),
  }
}

function SessionDestination() {
  const params = useParams()
  const location = useLocation()
  const queueState = readCurationQueueNavigationState(location.state)
  const backHref = queueState?.inventoryReturn?.href ?? '/curation'
  const backState = queueState?.inventoryReturn
    ? buildCurationInventoryBackState(queueState.inventoryReturn)
    : undefined

  return (
    <>
      <div>Workspace route for {params.sessionId}</div>
      <div data-testid="location-search">{location.search}</div>
      <div data-testid="location-state">{JSON.stringify(location.state)}</div>
      <RouterLink state={backState} to={backHref}>
        Back to inventory
      </RouterLink>
    </>
  )
}

function renderPage(mode: ThemeMode = 'dark', initialEntry = '/curation') {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  })

  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={createAppTheme(mode)}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route path="/curation" element={<CurationInventoryPage />} />
            <Route path="/curation/:sessionId" element={<SessionDestination />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  )
}

describe('CurationInventoryPage', () => {
  const listResponse: CurationSessionListResponse = {
    sessions: [
      {
        session_id: 'session-1',
        status: 'in_progress',
        adapter: {
          adapter_key: 'gene',
          display_label: 'Gene Adapter',
          color_token: 'teal',
          metadata: {},
        },
        document: {
          document_id: 'doc-1',
          files: [singleMainPdfFile({ documentId: 'doc-1' })],
          title: 'Alpha paper',
          pmid: '123456',
          doi: null,
          citation_label: null,
          pdf_url: null,
          viewer_url: null,
          publication_year: 2025,
        },
        flow_run_id: 'flow-1',
        progress: {
          total_candidates: 8,
          reviewed_candidates: 5,
          pending_candidates: 3,
          accepted_candidates: 4,
          rejected_candidates: 1,
          manual_candidates: 0,
        },
        validation: {
          state: 'completed',
          counts: {
            validated: 5,
            ambiguous: 1,
            not_found: 1,
            invalid_format: 0,
            conflict: 0,
            unresolved: 0,
            skipped: 1,
            overridden: 0,
          },
          last_validated_at: '2026-03-20T10:00:00Z',
          stale_field_keys: [],
          warnings: [],
        },
        evidence: {
          total_anchor_count: 10,
          resolved_anchor_count: 8,
          viewer_highlightable_anchor_count: 7,
          quality_counts: {
            exact_quote: 3,
            normalized_quote: 2,
            section_only: 1,
            page_only: 1,
            document_only: 1,
            unresolved: 2,
          },
          degraded: false,
          warnings: [],
        },
        current_candidate_id: 'candidate-1',
        created_by: {
          actor_id: 'curator-2',
          display_name: 'Jamie Creator',
          email: 'jamie@example.org',
        },
        prepared_at: '2026-03-18T10:00:00Z',
        last_worked_at: '2026-03-20T09:00:00Z',
        notes: 'Ready for review',
        warnings: [],
        tags: ['priority'],
      },
    ],
    page_info: {
      page: 1,
      page_size: 25,
      total_items: 1,
      total_pages: 1,
      has_next_page: false,
      has_previous_page: false,
    },
    applied_filters: {
      statuses: [],
      adapter_keys: [],
      tags: [],
      flow_run_id: null,
      origin_session_id: null,
      document_id: null,
      search: null,
      prepared_between: null,
      last_worked_between: null,
      saved_view_id: null,
    },
    sort_by: 'prepared_at',
    sort_direction: 'desc',
    flow_run_groups: [],
  }

  const statsResponse: CurationSessionStatsResponse = {
    stats: {
      total_sessions: 12,
      adapter_count: 2,
      new_sessions: 4,
      in_progress_sessions: 3,
      ready_for_submission_sessions: 2,
      paused_sessions: 1,
      submitted_sessions: 1,
      rejected_sessions: 1,
      submitted_last_7_days: 3,
    },
    applied_filters: listResponse.applied_filters,
  }

  const savedViewResponse: CurationSavedViewListResponse = {
    views: [
      {
        view_id: 'saved-view-1',
        name: 'My pending sessions',
        description: 'Only my active gene sessions',
        filters: {
          statuses: ['new'],
          adapter_keys: ['gene'],
          tags: [],
          flow_run_id: null,
          origin_session_id: 'chat-session-7',
          document_id: null,
          search: 'pending',
          prepared_between: null,
          last_worked_between: null,
          saved_view_id: null,
        },
        sort_by: 'adapter',
        sort_direction: 'asc',
        is_default: false,
        created_by: {
          actor_id: 'curator-1',
          display_name: 'Alex Curator',
          email: 'alex@example.org',
        },
        created_at: '2026-03-22T13:20:00Z',
        updated_at: '2026-03-22T13:20:00Z',
      },
    ],
  }

  const flowRunListResponse: CurationFlowRunListResponse = {
    flow_runs: [
      {
        flow_run_id: 'flow-1',
        display_label: 'flow-1',
        session_count: 1,
        reviewed_count: 1,
        pending_count: 1,
        submitted_count: 0,
        last_activity_at: '2026-03-20T09:00:00Z',
      },
    ],
    applied_filters: listResponse.applied_filters,
  }

  const flowRunSessionsResponse: CurationFlowRunSessionsResponse = {
    flow_run: flowRunListResponse.flow_runs[0],
    sessions: [
      {
        ...listResponse.sessions[0],
        document: {
          ...listResponse.sessions[0].document,
          title: 'Grouped alpha paper',
        },
      },
    ],
    page_info: {
      page: 1,
      page_size: 25,
      total_items: 1,
      total_pages: 1,
      has_next_page: false,
      has_previous_page: false,
    },
  }

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)

        if (url.startsWith('/api/curation-workspace/flow-runs/flow-1/sessions')) {
          return jsonResponse(flowRunSessionsResponse)
        }

        if (url.startsWith('/api/curation-workspace/flow-runs')) {
          return jsonResponse(flowRunListResponse)
        }

        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }

        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }

        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse(listResponse)
        }

        throw new Error(`Unexpected request: ${url}`)
      })
    )
  })

  afterEach(() => {
    clearCurationInventoryReturnSnapshot()
    vi.restoreAllMocks()
  })

  it('renders the compact 2-bar queue layout and navigates into a session workspace route', async () => {
    const user = userEvent.setup()
    renderPage()

    expect(await screen.findByRole('heading', { name: 'Curation Queue' })).toBeInTheDocument()
    expect(await screen.findByText('12 sessions · 3 submitted this week')).toBeInTheDocument()
    expect(screen.queryByText('Total Sessions')).not.toBeInTheDocument()
    expect(await screen.findByText('Alpha paper')).toBeInTheDocument()
    expect(screen.getByText('PMID:123456')).toBeInTheDocument()
    expect(screen.getAllByText('Gene Adapter').length).toBeGreaterThan(0)
    expect(screen.queryByText('Alex Curator')).not.toBeInTheDocument()
    expect(screen.getByText('5 / 8')).toBeInTheDocument()
    expect(screen.getByText('8 / 10 resolved')).toBeInTheDocument()

    await user.click(screen.getByText('Alpha paper'))

    expect(await screen.findByText('Workspace route for session-1')).toBeInTheDocument()
    expect(screen.getByTestId('location-state')).toHaveTextContent('"queueRequest"')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"sort_by":"prepared_at"')
  }, 15000) // Initial inventory hydration plus route navigation can exceed the default timeout in the full suite.

  it('re-queries the inventory when status tabs, adapter filter, sort headers, or search change', async () => {
    const user = userEvent.setup()
    renderPage('light')

    await screen.findByText('Alpha paper')

    await user.click(screen.getByRole('button', { name: /New\s*4/i }))
    await waitFor(() => {
      const sessionListCalls = vi
        .mocked(global.fetch)
        .mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))

      expect(sessionListCalls.some((url) => url.includes('status=new'))).toBe(true)
    })

    await user.selectOptions(screen.getByLabelText('Filter by adapter'), 'gene')
    await waitFor(() => {
      const sessionListCalls = vi
        .mocked(global.fetch)
        .mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))

      expect(sessionListCalls.some((url) => url.includes('adapter_key=gene'))).toBe(true)
    })

    await user.click(screen.getByRole('button', { name: 'Adapter' }))
    await waitFor(() => {
      const sessionListCalls = vi
        .mocked(global.fetch)
        .mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))

      expect(sessionListCalls.some((url) => url.includes('sort_by=adapter'))).toBe(true)
    })

    fireEvent.change(screen.getByLabelText('Search sessions'), {
      target: { value: 'beta' },
    })
    await waitFor(() => {
      const sessionListCalls = vi
        .mocked(global.fetch)
        .mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))

      expect(sessionListCalls.some((url) => url.includes('search=beta'))).toBe(true)
    })
  }, 25000) // Filter-driven refetches plus MUI interactions can exceed 15s under full-suite load on slower dev hosts.

  it('offers no scope toggle or curator filter, and never sends them', async () => {
    renderPage()

    await screen.findByText('Alpha paper')

    expect(screen.queryByRole('button', { name: 'Show all' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'My inventory' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Curator' })).not.toBeInTheDocument()
    const sessionListCalls = vi
      .mocked(global.fetch)
      .mock.calls
      .map(([url]) => String(url))
      .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))
    expect(sessionListCalls.length).toBeGreaterThan(0)
    for (const url of sessionListCalls) {
      expect(url).not.toContain('inventory_scope=')
      expect(url).not.toContain('curator_id=')
    }
  })

  it('applies a saved view through the inventory hook and re-queries the session list', async () => {
    const user = userEvent.setup()
    renderPage()

    await screen.findByText('Alpha paper')

    await user.selectOptions(
      await screen.findByLabelText('Saved view'),
      savedViewResponse.views[0].view_id,
    )

    await waitFor(() => {
      const sessionListCalls = vi
        .mocked(global.fetch)
        .mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))

      expect(
        sessionListCalls.some((url) =>
          url.includes('status=new') &&
          url.includes('adapter_key=gene') &&
          url.includes('search=pending') &&
          url.includes('sort_by=adapter') &&
          url.includes('sort_direction=asc') &&
          url.includes('saved_view_id=saved-view-1') &&
          !url.includes('origin_session_id=')
        ),
      ).toBe(true)
    })
  })

  it('switches into flow-run mode from the top header bar and expands grouped sessions', async () => {
    const user = userEvent.setup()
    renderPage()

    await screen.findByText('Alpha paper')

    await user.click(screen.getByRole('button', { name: 'Flow runs' }))

    expect(await screen.findByText('Flow run flow-1')).toBeInTheDocument()
    expect(
      screen.getByText('Flow runs are ordered by latest activity. Expand a flow run to load its sessions.')
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Curator' })).not.toBeInTheDocument()

    await user.click(screen.getByText('Flow run flow-1'))

    expect(await screen.findByText('Grouped alpha paper')).toBeInTheDocument()
  }, 15000) // Flow-run regrouping triggers multiple async inventory refetch/render passes that can exceed 5s in CI.

  it('surfaces a compact inline Retry stats control when stats fail while keeping the table usable', async () => {
    const user = userEvent.setup()
    let statsCallCount = 0

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)

        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          statsCallCount += 1
          if (statsCallCount === 1) {
            return new Response(JSON.stringify({ detail: 'Stats offline' }), {
              status: 503,
              headers: { 'Content-Type': 'application/json' },
            })
          }
          return jsonResponse(statsResponse)
        }

        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse(listResponse)
        }

        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }

        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage()

    expect(await screen.findByText('Alpha paper')).toBeInTheDocument()
    expect(await screen.findByText('Stats unavailable')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Retry stats' }))

    expect(await screen.findByText('12 sessions · 3 submitted this week')).toBeInTheDocument()
  }, 15000)

  it('shows a subtle refresh indicator while a filtered stats refetch is pending', async () => {
    const user = userEvent.setup()
    const pendingStatsResponse = deferredResponse(statsResponse)
    let statsRequestCount = 0

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)

        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          statsRequestCount += 1

          if (statsRequestCount === 1) {
            return jsonResponse(statsResponse)
          }

          return pendingStatsResponse.promise
        }

        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse(listResponse)
        }

        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }

        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage()

    await screen.findByText('12 sessions · 3 submitted this week')
    await user.selectOptions(screen.getByLabelText('Filter by adapter'), 'gene')

    await waitFor(() => {
      expect(screen.getByLabelText('Refreshing queue')).toBeInTheDocument()
    })

    pendingStatsResponse.resolve()

    await waitFor(() => {
      expect(screen.queryByLabelText('Refreshing queue')).not.toBeInTheDocument()
    })
  }, 15000) // Full-suite refetch timing on slower CI/dev hosts can exceed the default 5s despite the behavior being correct.

  it('hydrates ?flow_run_id from URL, renders friendly batch chip, and preserves flow_run_id on session navigation', async () => {
    const user = userEvent.setup()
    const batchId = 'batch-url-99'

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse({
            ...listResponse,
            flow_run_groups: [{
              flow_run_id: batchId,
              display_label: 'Gene Extraction · Dec 8, 2026',
              session_count: 1,
              reviewed_count: 0,
              pending_count: 1,
              submitted_count: 0,
              last_activity_at: '2026-12-08T12:00:00Z',
            }],
          })
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage('dark', `/curation?flow_run_id=${batchId}`)

    await waitFor(() => {
      expect(screen.getByTestId('active-batch-filter-chip')).toHaveTextContent(
        'Batch: Gene Extraction · Dec 8, 2026',
      )
    })
    const sessionCalls = vi.mocked(global.fetch).mock.calls
      .map(([input]) => String(input))
      .filter((url) => url.startsWith('/api/curation-workspace/sessions?'))
    expect(sessionCalls.some((url) => url.includes(`flow_run_id=${batchId}`) && url.includes('group_by_flow_run=true'))).toBe(true)

    await user.click(await screen.findByText('Alpha paper'))
    expect(await screen.findByText('Workspace route for session-1')).toBeInTheDocument()
    expect(screen.getByTestId('location-search')).toHaveTextContent(`?flow_run_id=${batchId}`)
    expect(screen.getByTestId('location-state')).toHaveTextContent(`"flow_run_id":"${batchId}"`)
  })

  it('scopes BatchGroupRow nested clicks to the clicked flow run in URL and queue state', async () => {
    const user = userEvent.setup()
    const batchId = 'batch-grouped-7'
    const flowRunList: CurationFlowRunListResponse = {
      flow_runs: [{
        flow_run_id: batchId,
        display_label: 'Allele Flow · Dec 8, 2026',
        session_count: 1,
        reviewed_count: 0,
        pending_count: 1,
        submitted_count: 0,
        last_activity_at: '2026-12-08T12:00:00Z',
      }],
      applied_filters: {},
    }
    const flowRunSessions: CurationFlowRunSessionsResponse = {
      flow_run: flowRunList.flow_runs[0],
      sessions: listResponse.sessions,
      page_info: listResponse.page_info,
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse(listResponse)
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        if (url.startsWith('/api/curation-workspace/flow-runs?') || url === '/api/curation-workspace/flow-runs') {
          return jsonResponse(flowRunList)
        }
        if (url.startsWith(`/api/curation-workspace/flow-runs/${batchId}/sessions`)) {
          return jsonResponse(flowRunSessions)
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage('dark', '/curation?view=flow_runs')

    await user.click(await screen.findByText('Flow run Allele Flow · Dec 8, 2026'))
    await user.click(await screen.findByText('Alpha paper'))

    expect(await screen.findByText('Workspace route for session-1')).toBeInTheDocument()
    expect(screen.getByTestId('location-search')).toHaveTextContent(`?flow_run_id=${batchId}`)
    expect(screen.getByTestId('location-state')).toHaveTextContent(`"flow_run_id":"${batchId}"`)
  })

  it('restores page, filters, sort, and scroll position when clicking Back to inventory', async () => {
    const user = userEvent.setup()
    const rafSpy = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback: FrameRequestCallback) => {
        callback(0)
        return 1
      })

    const page1Session = listResponse.sessions[0]
    const page2Session = {
      ...page1Session,
      session_id: 'session-26',
      document: {
        ...page1Session.document,
        document_id: 'doc-26',
        title: 'Page Two Paper',
        pmid: '999926',
      },
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          const parsed = new URL(url, 'http://localhost')
          const requestedPage = Number(parsed.searchParams.get('page') ?? '1')
          return jsonResponse({
            ...listResponse,
            sessions: requestedPage === 2 ? [page2Session] : [page1Session],
            page_info: {
              page: requestedPage,
              page_size: 25,
              total_items: 40,
              total_pages: 2,
              has_next_page: requestedPage < 2,
              has_previous_page: requestedPage > 1,
            },
          })
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage()

    expect(await screen.findByText('Alpha paper')).toBeInTheDocument()

    // Apply a status filter, switch to page 2, and scroll down the inventory container.
    await user.click(screen.getByRole('button', { name: /New\s*4/i }))
    await user.click(screen.getByRole('button', { name: /go to page 2/i }))
    expect(await screen.findByText('Page Two Paper')).toBeInTheDocument()

    const scrollContainer = screen.getByTestId('curation-inventory-scroll-container')
    scrollContainer.scrollTop = 420

    await user.click(screen.getByText('Page Two Paper'))
    expect(await screen.findByText('Workspace route for session-26')).toBeInTheDocument()
    expect(screen.getByTestId('location-state')).toHaveTextContent('"href":"/curation?status=new&page=2"')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"scrollTop":420')

    // Click Back to inventory -> should return directly to page 2 with status=new and scrollTop=420.
    await user.click(screen.getByRole('link', { name: 'Back to inventory' }))
    expect(await screen.findByText('Page Two Paper')).toBeInTheDocument()

    await waitFor(() => {
      expect(screen.getByTestId('curation-inventory-scroll-container').scrollTop).toBe(420)
    })
    expect(screen.getByRole('button', { name: 'page 2' })).toHaveAttribute('aria-current', 'page')
    rafSpy.mockRestore()
  }, 20000)

  it('clamps to the last available page when returning to a page that shrank after filtering', async () => {
    const page2Session = {
      ...listResponse.sessions[0],
      session_id: 'session-20',
      document: {
        ...listResponse.sessions[0].document,
        title: 'Clamped Last Page Paper',
      },
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          const parsed = new URL(url, 'http://localhost')
          const requestedPage = Number(parsed.searchParams.get('page') ?? '1')
          return jsonResponse({
            ...listResponse,
            sessions: requestedPage === 2 ? [page2Session] : [],
            page_info: {
              page: requestedPage,
              page_size: 25,
              total_items: 30,
              total_pages: 2,
              has_next_page: false,
              has_previous_page: requestedPage > 1,
            },
          })
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage('dark', '/curation?status=in_progress&page=3')

    expect(await screen.findByText('Clamped Last Page Paper')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'page 2' })).toHaveAttribute('aria-current', 'page')
  }, 15000)

  it('restores expanded flow-run group, inner page, and scroll position in Flow runs view', async () => {
    const user = userEvent.setup()
    const rafSpy = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback: FrameRequestCallback) => {
        callback(0)
        return 1
      })

    const batchId = 'batch-grouped-9'
    const flowRunList: CurationFlowRunListResponse = {
      flow_runs: [{
        flow_run_id: batchId,
        display_label: 'Disease Batch · Dec 31, 2026',
        session_count: 35,
        reviewed_count: 10,
        pending_count: 25,
        submitted_count: 0,
        last_activity_at: '2026-12-31T12:00:00Z',
      }],
      applied_filters: {},
    }
    const page1Session = listResponse.sessions[0]
    const page2Session = {
      ...page1Session,
      session_id: 'session-grouped-2',
      document: {
        ...page1Session.document,
        title: 'Grouped Page 2 Paper',
      },
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse(listResponse)
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        if (url.startsWith('/api/curation-workspace/flow-runs?') || url === '/api/curation-workspace/flow-runs') {
          return jsonResponse(flowRunList)
        }
        if (url.startsWith(`/api/curation-workspace/flow-runs/${batchId}/sessions`)) {
          const parsed = new URL(url, 'http://localhost')
          const requestedPage = Number(parsed.searchParams.get('page') ?? '1')
          return jsonResponse({
            flow_run: flowRunList.flow_runs[0],
            sessions: requestedPage === 2 ? [page2Session] : [page1Session],
            page_info: {
              page: requestedPage,
              page_size: 25,
              total_items: 35,
              total_pages: 2,
              has_next_page: requestedPage < 2,
              has_previous_page: requestedPage > 1,
            },
          })
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    renderPage('dark', '/curation?view=flow_runs')

    await user.click(await screen.findByText('Flow run Disease Batch · Dec 31, 2026'))
    expect(await screen.findByText('Alpha paper')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /go to page 2/i }))
    expect(await screen.findByText('Grouped Page 2 Paper')).toBeInTheDocument()

    screen.getByTestId('curation-inventory-scroll-container').scrollTop = 315

    await user.click(screen.getByText('Grouped Page 2 Paper'))
    expect(await screen.findByText('Workspace route for session-grouped-2')).toBeInTheDocument()
    expect(screen.getByTestId('location-state')).toHaveTextContent(`"expandedFlowRunId":"${batchId}"`)
    expect(screen.getByTestId('location-state')).toHaveTextContent('"flowRunPage":2')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"scrollTop":315')

    await user.click(screen.getByRole('link', { name: 'Back to inventory' }))
    expect(await screen.findByText('Grouped Page 2 Paper')).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.getByTestId('curation-inventory-scroll-container').scrollTop).toBe(315)
    })
    rafSpy.mockRestore()
  }, 20000)

  it('restores scroll position from sessionStorage on POP navigation (browser Back)', async () => {
    const rafSpy = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback: FrameRequestCallback) => {
        callback(0)
        return 1
      })

    saveCurationInventoryReturnSnapshot({
      href: '/curation?page=2',
      scrollTop: 280,
      sessionId: 'session-1',
    })

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.startsWith('/api/curation-workspace/sessions/stats')) {
          return jsonResponse(statsResponse)
        }
        if (url === '/api/curation-workspace/views') {
          return jsonResponse(savedViewResponse)
        }
        if (url.startsWith('/api/curation-workspace/sessions')) {
          return jsonResponse({
            ...listResponse,
            page_info: {
              page: 2,
              page_size: 25,
              total_items: 40,
              total_pages: 2,
              has_next_page: false,
              has_previous_page: true,
            },
          })
        }
        throw new Error(`Unexpected request: ${url}`)
      })
    )

    // Initial MemoryRouter entry has navigationType === 'POP'.
    renderPage('dark', '/curation?page=2')

    expect(await screen.findByText('Alpha paper')).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.getByTestId('curation-inventory-scroll-container').scrollTop).toBe(280)
    })
    rafSpy.mockRestore()
  }, 15000)
})
