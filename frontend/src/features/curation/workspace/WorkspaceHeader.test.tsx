import type { ComponentProps } from 'react'

import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'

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
  it('renders the paper title, borderless metadata line, review progress readout, and navigation slot content', () => {
    renderHeader({
      navigationSlot: <div>Queue navigation slot</div>,
      referenceSlot: <span>REF:10100001</span>,
    })

    expect(
      screen.getByRole('link', { name: /back to inventory/i }),
    ).toHaveAttribute('href', '/curation')
    expect(screen.getByRole('heading', { name: 'Annotation-ready paper' })).toBeInTheDocument()

    const metaLine = screen.getByTestId('workspace-metadata-line')
    expect(metaLine).toHaveTextContent('PMID:123456')
    expect(metaLine).toHaveTextContent('Gene')
    expect(metaLine).toHaveTextContent('In Progress')
    expect(metaLine).toHaveTextContent('REF:10100001')

    const progress = screen.getByTestId('workspace-review-progress')
    expect(progress).toHaveTextContent('3 / 5 reviewed')
    expect(screen.getByRole('progressbar', { name: /3 of 5 reviewed/i })).toBeInTheDocument()

    expect(screen.getByTestId('workspace-header-navigation-slot')).toBeInTheDocument()
    expect(screen.getByText('Queue navigation slot')).toBeInTheDocument()
  })

  it('does not render the navigation slot container when none is provided', () => {
    renderHeader()

    expect(screen.queryByTestId('workspace-header-navigation-slot')).not.toBeInTheDocument()
  })

  it('opens a paper details popover with full metadata and Session ID when clicking the paper title', async () => {
    const user = userEvent.setup()
    renderHeader()

    await user.click(screen.getByTestId('workspace-paper-title-button'))

    const dialog = screen.getByRole('dialog', { name: 'Paper details' })
    expect(within(dialog).getByText('Annotation-ready paper')).toBeInTheDocument()
    expect(within(dialog).getByText('123456')).toBeInTheDocument()
    expect(within(dialog).getByText('10.1000/example')).toBeInTheDocument()
    expect(within(dialog).getByText('session-1')).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: /copy session id/i })).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog', { name: 'Paper details' })).not.toBeInTheDocument()
  })

  it('renders a Show PDF restore button only when the PDF pane is collapsed', async () => {
    const user = userEvent.setup()
    const onShowPdf = vi.fn()
    const { rerender } = renderHeader({ isPdfVisible: true, onShowPdf })
    expect(screen.queryByRole('button', { name: 'Show PDF' })).not.toBeInTheDocument()

    rerender(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <WorkspaceHeader isPdfVisible={false} onShowPdf={onShowPdf} session={buildSession()} />
        </MemoryRouter>
      </ThemeProvider>,
    )

    const restoreBtn = screen.getByRole('button', { name: 'Show PDF' })
    await user.click(restoreBtn)
    expect(onShowPdf).toHaveBeenCalledTimes(1)
  })

  it.each(['light', 'dark'] as const)('keeps header legible and wrappable in %s mode', (mode) => {
    renderHeader(undefined, mode)

    const modeTheme = createAppTheme(mode)
    expect(screen.getByTestId('workspace-header')).toHaveStyle({
      flexWrap: 'wrap',
      backgroundColor: modeTheme.palette.background.paper,
    })
    expect(screen.getByRole('link', { name: /back to inventory/i })).toHaveStyle({
      color: modeTheme.palette.text.primary,
    })
  })

  it('reports truthful Copy Session ID feedback for clipboard success and failure', async () => {
    const user = userEvent.setup()
    const writeText = vi.fn().mockRejectedValueOnce(new Error('Denied')).mockResolvedValueOnce(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    renderHeader()
    await user.click(screen.getByTestId('workspace-paper-title-button'))
    const dialog = screen.getByRole('dialog', { name: 'Paper details' })

    await user.click(within(dialog).getByRole('button', { name: 'Copy Session ID' }))
    expect(await within(dialog).findByRole('button', { name: 'Copy failed' })).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Copy failed' }))
    expect(await within(dialog).findByRole('button', { name: 'Copied' })).toBeInTheDocument()
    expect(writeText).toHaveBeenCalledWith('session-1')
  })

  it('omits trailing middot when no referenceSlot is rendered', () => {
    renderHeader()
    const metaLine = screen.getByTestId('workspace-metadata-line')
    expect(metaLine.textContent?.trim().endsWith('·')).toBe(false)
  })

  it('shows a pending-supplements status pill for live pending or extraction-time unread supplements', () => {
    const base = buildSession()
    const sessionWithLive = {
      ...base,
      document: {
        ...base.document,
        pending_supplements: [
          { pending_key: 'k-s1', display_name: 'Table_S1.pdf', state: 'waiting' as const, pause_reason: null },
        ],
      },
    }
    const { rerender } = renderHeader({ session: sessionWithLive })
    expect(screen.getByTestId('workspace-pending-supplements-pill')).toHaveTextContent(
      '1 supplement pending',
    )

    const sessionWithExtractionPending = {
      ...base,
      extraction_results: [
        {
          extraction_result_id: 'ext-1',
          document_id: 'doc-1',
          adapter_key: 'gene',
          agent_key: 'gene_extractor',
          source_kind: 'chat' as const,
          candidate_count: 1,
          payload_json: {},
          created_at: '2026-03-20T12:00:00Z',
          metadata: {
            pending_supplements_at_extraction: [
              { pending_key: 'k-s2', display_name: 'Table_S2.xlsx', state: 'waiting', pause_reason: null },
              { pending_key: 'k-s3', display_name: 'Table_S3.pdf', state: 'adding', pause_reason: null },
            ],
          },
        },
      ],
    }
    rerender(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <WorkspaceHeader session={sessionWithExtractionPending} />
        </MemoryRouter>
      </ThemeProvider>,
    )
    expect(screen.getByTestId('workspace-pending-supplements-pill')).toHaveTextContent(
      '2 supplements unread at extraction',
    )
  })
})
