import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ThemeProvider } from '@mui/material/styles'
import { render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import theme from '@/theme'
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
    prepared_at: '2026-03-20T12:00:00Z',
    warnings: [],
    tags: [],
    ...overrides,
  }
}

function renderTable(sessions: CurationSessionSummary[]) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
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
          onSortChange={vi.fn()}
          onRowClick={vi.fn()}
          onPageChange={vi.fn()}
          onPageSizeChange={vi.fn()}
          onRetry={vi.fn()}
          onClearFilters={vi.fn()}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  )
}

describe('CurationInventoryTable', () => {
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
    expect(within(withHiddenRow).getByText('8 total')).toBeInTheDocument()
    expect(within(withHiddenRow).getByText('0 reviewed · 3 hidden')).toBeInTheDocument()

    const withoutHiddenRow = screen.getByText('Standard curation paper').closest('tr')!
    expect(within(withoutHiddenRow).getByText('5 total')).toBeInTheDocument()
    expect(within(withoutHiddenRow).getByText('4 reviewed')).toBeInTheDocument()
    expect(within(withoutHiddenRow).queryByText(/\d+ hidden/i)).not.toBeInTheDocument()
  })
})
