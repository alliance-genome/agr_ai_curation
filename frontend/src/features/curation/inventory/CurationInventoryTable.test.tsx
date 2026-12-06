import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ThemeProvider } from '@mui/material/styles'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ComponentProps } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import { createAppTheme, type ThemeMode } from '@/theme'
import type { CurationSessionSummary } from '../types'
import CurationInventoryTable from './CurationInventoryTable'

function buildSession(
  overrides?: Partial<CurationSessionSummary>,
): CurationSessionSummary {
  return {
    session_id: 'session-1',
    status: 'in_progress',
    adapter: {
      adapter_key: 'generic',
      display_label: 'Custom widget',
      color_token: 'teal',
      metadata: {},
    },
    document: {
      document_id: 'doc-1',
      files: [singleMainPdfFile({ documentId: 'doc-1' })],
      title: 'Widget layout paper',
      pmid: '123456',
      reference_curie: 'AGRKB:101000001',
    },
    progress: {
      total_candidates: 8,
      reviewed_candidates: 2,
      pending_candidates: 6,
      accepted_candidates: 2,
      rejected_candidates: 0,
      manual_candidates: 0,
      hidden_candidates: 0,
    },
    validation: {
      state: 'completed',
      counts: {
        validated: 5,
        ambiguous: 1,
        not_found: 0,
        invalid_format: 0,
        conflict: 0,
        unresolved: 0,
        skipped: 0,
        overridden: 0,
      },
      stale_field_keys: [],
      warnings: [],
    },
    evidence: {
      total_anchor_count: 10,
      resolved_anchor_count: 8,
      viewer_highlightable_anchor_count: 7,
      quality_counts: {
        exact_quote: 4,
        normalized_quote: 2,
        section_only: 1,
        page_only: 1,
        document_only: 0,
        unresolved: 2,
      },
      degraded: false,
      warnings: [],
    },
    prepared_at: '2026-03-20T12:00:00Z',
    last_worked_at: '2026-03-21T15:30:00Z',
    warnings: [],
    tags: [],
    ...overrides,
  }
}

function renderTable(
  sessions: CurationSessionSummary[],
  options?: {
    mode?: ThemeMode
    props?: Partial<ComponentProps<typeof CurationInventoryTable>>
  },
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const onSortChange = vi.fn()
  const onRowClick = vi.fn()

  const result = render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={createAppTheme(options?.mode ?? 'dark')}>
        <CurationInventoryTable
          filters={{}}
          sessions={sessions}
          pageInfo={{
            page: 1,
            page_size: 25,
            total_items: sessions.length,
            total_pages: 1,
            has_next_page: false,
            has_previous_page: false,
          }}
          sortBy="prepared_at"
          sortDirection="desc"
          hasActiveFilters={false}
          isLoading={false}
          isRefreshing={false}
          onSortChange={onSortChange}
          onRowClick={onRowClick}
          onPageChange={vi.fn()}
          onPageSizeChange={vi.fn()}
          onRetry={vi.fn()}
          onClearFilters={vi.fn()}
          {...options?.props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  )

  return { ...result, onSortChange, onRowClick }
}

describe('CurationInventoryTable', () => {
  it('renders the streamlined 6 columns with status pill, mono identifiers, merged checks/evidence, and sortable headers', async () => {
    const user = userEvent.setup()
    const { onSortChange, onRowClick } = renderTable([buildSession()])

    const headerCells = screen.getAllByRole('columnheader')
    expect(headerCells).toHaveLength(6)

    expect(screen.getByTestId('session-status-pill-in_progress')).toHaveTextContent('In Progress')
    expect(screen.getByText('Widget layout paper')).toBeInTheDocument()
    expect(screen.getByText('PMID:123456 · AGRKB:101000001')).toBeInTheDocument()
    expect(screen.getByText('Custom widget')).toBeInTheDocument()
    expect(screen.getByText('2 / 8')).toBeInTheDocument()
    expect(screen.getByText('5 valid · 1 warn')).toBeInTheDocument()
    expect(screen.getByText('8 / 10 resolved')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Checks' }))
    expect(onSortChange).toHaveBeenCalledWith('validation')

    await user.click(screen.getByRole('button', { name: 'Evidence' }))
    expect(onSortChange).toHaveBeenCalledWith('evidence')

    await user.click(screen.getByRole('button', { name: 'Updated' }))
    expect(onSortChange).toHaveBeenCalledWith('last_worked_at')

    await user.click(screen.getByText('Widget layout paper'))
    expect(onRowClick).toHaveBeenCalledWith('session-1')
  })

  it('shows hidden count next to review progress only when hidden_candidates is above 0', () => {
    const withHidden = buildSession({
      session_id: 'session-with-hidden',
      document: {
        document_id: 'doc-1',
        files: [singleMainPdfFile({ documentId: 'doc-1' })],
        title: 'Paper with hidden records',
        pmid: '111111',
      },
      progress: {
        total_candidates: 8,
        reviewed_candidates: 0,
        pending_candidates: 8,
        accepted_candidates: 0,
        rejected_candidates: 0,
        manual_candidates: 0,
        hidden_candidates: 3,
      },
    })
    const withoutHidden = buildSession({
      session_id: 'session-no-hidden',
      document: {
        document_id: 'doc-2',
        files: [singleMainPdfFile({ documentId: 'doc-2' })],
        title: 'Standard curation paper',
        pmid: '222222',
      },
      progress: {
        total_candidates: 5,
        reviewed_candidates: 4,
        pending_candidates: 1,
        accepted_candidates: 4,
        rejected_candidates: 0,
        manual_candidates: 0,
        hidden_candidates: 0,
      },
    })

    renderTable([withHidden, withoutHidden])

    const withHiddenRow = screen.getByText('Paper with hidden records').closest('tr')!
    expect(within(withHiddenRow).getByText('0 / 8')).toBeInTheDocument()
    expect(within(withHiddenRow).getByText('3 hidden')).toBeInTheDocument()

    const withoutHiddenRow = screen.getByText('Standard curation paper').closest('tr')!
    expect(within(withoutHiddenRow).getByText('4 / 5')).toBeInTheDocument()
    expect(within(withoutHiddenRow).queryByText(/\d+ hidden/i)).not.toBeInTheDocument()
  })

  it('renders cleanly in light theme with filename fallback when PMID and AGRKB are absent', () => {
    const filenameOnlySession = buildSession({
      session_id: 'session-light',
      status: 'submitted',
      document: {
        document_id: 'doc-light',
        files: [singleMainPdfFile({ documentId: 'doc-light' })],
        title: 'Light mode paper',
        filename: 'fly-gene-paper.pdf',
      },
      last_worked_at: null,
    })

    renderTable([filenameOnlySession], { mode: 'light' })

    expect(screen.getByTestId('session-status-pill-submitted')).toHaveTextContent('Submitted')
    expect(screen.getByText('Light mode paper')).toBeInTheDocument()
    expect(screen.getByText('fly-gene-paper.pdf')).toBeInTheDocument()
  })

  it('displays Not started in the Updated cell for unworked sessions while retaining Prepared in the tooltip', async () => {
    const user = userEvent.setup()
    const unworkedSession = buildSession({
      session_id: 'session-unworked',
      status: 'new',
      prepared_at: '2026-03-20T12:00:00Z',
      last_worked_at: null,
    })

    renderTable([unworkedSession])

    const updatedText = screen.getByText('Not started')
    expect(updatedText).toBeInTheDocument()

    await user.hover(updatedText)

    expect(await screen.findByText(/Prepared: Mar 20, 2026/i)).toBeInTheDocument()
    expect(screen.getByText('Last worked: Not started')).toBeInTheDocument()
  })
})
