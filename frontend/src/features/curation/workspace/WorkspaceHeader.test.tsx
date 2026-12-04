import type { ComponentProps } from 'react'

import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it } from 'vitest'

import type { CurationReviewSession } from '@/features/curation/types'
import theme, { createAppTheme, type ThemeMode } from '@/theme'
import WorkspaceHeader from './WorkspaceHeader'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

function buildSession(): CurationReviewSession {
  return {
    session_id: 'session-1',
    status: 'in_progress',
    adapter: {
      adapter_key: 'gene',
      display_label: 'Gene',
      color_token: 'green',
      metadata: {},
    },
    document: {
      document_id: 'document-1',
      files: [singleMainPdfFile({ documentId: 'document-1' })],
      title: 'Annotation-ready paper',
      pmid: '123456',
      doi: '10.1000/example',
      pdf_url: '/api/documents/document-1.pdf',
      viewer_url: '/api/documents/document-1.pdf',
    },
    progress: {
      total_candidates: 5,
      reviewed_candidates: 3,
      pending_candidates: 2,
      accepted_candidates: 2,
      rejected_candidates: 1,
      manual_candidates: 0,
    },
    current_candidate_id: 'candidate-1',
    prepared_at: '2026-03-20T12:00:00Z',
    warnings: [],
    tags: [],
    session_version: 2,
    extraction_results: [],
  }
}

function renderHeader(
  props?: Partial<ComponentProps<typeof WorkspaceHeader>>,
  mode?: ThemeMode,
) {
  return render(
    <ThemeProvider theme={mode ? createAppTheme(mode) : theme}>
      <MemoryRouter>
        <WorkspaceHeader session={buildSession()} {...props} />
      </MemoryRouter>
    </ThemeProvider>,
  )
}

describe('WorkspaceHeader', () => {
  it('renders the title, metadata, badges, and navigation slot content', () => {
    renderHeader({
      navigationSlot: <div>Queue navigation slot</div>,
    })

    expect(
      screen.getByRole('link', { name: /back to inventory/i }),
    ).toHaveAttribute('href', '/curation')
    expect(screen.getByRole('heading', { name: 'Gene review' })).toBeInTheDocument()
    expect(screen.getByText('5 records')).toBeInTheDocument()
    expect(screen.getByText(/Annotation-ready paper · PMID 123456/)).toHaveTextContent(
      'Annotation-ready paper · PMID 123456 • DOI 10.1000/example',
    )
    expect(screen.getAllByText('Gene')).toHaveLength(1)
    expect(screen.getByText('3/5')).toBeInTheDocument()
    expect(screen.getByText('In Progress')).toBeInTheDocument()
    expect(screen.getByTestId('workspace-header-navigation-slot')).toBeInTheDocument()
    expect(screen.getByText('Queue navigation slot')).toBeInTheDocument()
  })

  it('does not render the navigation slot container when none is provided', () => {
    renderHeader()

    expect(screen.queryByTestId('workspace-header-navigation-slot')).not.toBeInTheDocument()
  })

  it('uses the pane itself as the responsive boundary and allows metadata to wrap', () => {
    renderHeader()

    const header = screen.getByTestId('workspace-header')
    expect(header).toHaveStyle({ containerType: 'inline-size' })
    expect(header.firstElementChild).toHaveStyle({ flexWrap: 'wrap', gap: '10px' })
  })

  it.each(['light', 'dark'] as const)('keeps header navigation legible in %s mode', (mode) => {
    renderHeader(undefined, mode)

    const modeTheme = createAppTheme(mode)
    expect(screen.getByRole('link', { name: /back to inventory/i })).toHaveStyle({
      color: mode === 'dark' ? modeTheme.palette.primary.light : modeTheme.palette.primary.main,
    })
  })

  it('shows hidden count next to progress only when hidden_candidates is above 0', () => {
    const { rerender } = renderHeader()
    expect(screen.queryByText(/hidden/i)).not.toBeInTheDocument()

    const sessionWithHidden = buildSession()
    sessionWithHidden.progress = {
      ...sessionWithHidden.progress,
      total_candidates: 8,
      reviewed_candidates: 0,
      pending_candidates: 8,
      hidden_candidates: 3,
    }

    rerender(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <WorkspaceHeader session={sessionWithHidden} />
        </MemoryRouter>
      </ThemeProvider>,
    )

    expect(screen.getByText('8 records')).toBeInTheDocument()
    expect(screen.getByText('0/8')).toBeInTheDocument()
    expect(screen.getByText('3 hidden')).toBeInTheDocument()
  })
})
