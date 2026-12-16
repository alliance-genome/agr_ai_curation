import { createRef } from 'react'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '../../test/test-utils'
import { createAppTheme } from '@/theme'

import { PdfViewerChrome } from './PdfViewerChrome'
import type { PdfViewerNavigationResult } from './pdfEvidenceNavigation'
import type { ViewerDocument } from './pdfViewerTypes'
import { MAIN_FILE_ID, singleMainPdfFile } from './viewerFilesFixtures'

const paperDocument: ViewerDocument = {
  documentId: 'doc-1',
  files: [singleMainPdfFile({ documentId: 'doc-1', displayName: 'paper.pdf', pageCount: 12 })],
  activeFileId: MAIN_FILE_ID,
  mainFileUnavailable: false,
  unavailableFiles: [],
  loadedAt: '2026-04-27T00:00:00.000Z',
}

const defaultUploadDialog = {
  open: false,
  dismissedToBackground: false,
  fileName: '',
  stage: 'uploading',
  progress: 0,
  message: '',
}

const buildChromeProps = (
  overrides: Partial<Parameters<typeof PdfViewerChrome>[0]> = {},
): Parameters<typeof PdfViewerChrome>[0] => ({
  activeDocument: null,
  activeFile: null,
  fileAnnouncement: '',
  idleNotice: null,
  onSelectFile: vi.fn(),
  textNavigation: null,
  onTextNavigationResult: vi.fn(),
  onDismissNavigationResult: vi.fn(),
  status: 'idle',
  error: null,
  retryKey: 0,
  viewerSrc: '/pdfjs/web/viewer.html',
  iframeRef: createRef<HTMLIFrameElement>(),
  navigationResult: null,
  navigationBannerMessage: null,
  dragActive: false,
  uploadInFlight: false,
  dropError: null,
  uploadDialog: defaultUploadDialog,
  currentPage: 1,
  zoomLevel: 100,
  searchQuery: '',
  searchCurrent: null,
  searchTotal: null,
  searchNotFound: false,
  onDragEnter: vi.fn(),
  onDragOver: vi.fn(),
  onDragLeave: vi.fn(),
  onDrop: vi.fn(),
  onRetry: vi.fn(),
  onCloseUploadDialog: vi.fn(),
  onPreviousPage: vi.fn(),
  onNextPage: vi.fn(),
  onZoomOut: vi.fn(),
  onZoomIn: vi.fn(),
  onZoomAuto: vi.fn(),
  onSearchQueryChange: vi.fn(),
  onSearchNext: vi.fn(),
  onSearchPrevious: vi.fn(),
  ...overrides,
})

const renderChrome = (overrides: Partial<Parameters<typeof PdfViewerChrome>[0]> = {}) => {
  return render(<PdfViewerChrome {...buildChromeProps(overrides)} />)
}

describe('PdfViewerChrome', () => {
  it('renders the empty drop zone chrome without an active document', () => {
    renderChrome()

    expect(screen.getByText('No document loaded')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'PDF drop zone' })).toBeInTheDocument()
    expect(screen.getByText('Drag and drop a PDF here to upload')).toBeInTheDocument()
    expect(screen.getByText(/For one or multiple uploads/)).toHaveTextContent(
      'For one or multiple uploads, open Documents in the top navigation bar, then select Add Literature and use Upload PDFs.',
    )
    expect(screen.getByTitle('PDF Viewer')).toHaveAttribute('src', '/pdfjs/web/viewer.html')
    expect(screen.getByTitle('PDF Viewer')).toHaveStyle({ pointerEvents: 'none' })
  })

  it.each(['No document loaded', 'Drag and drop a PDF here to upload'])(
    'routes a PDF dropped on %s to the uploader exactly once', (label) => {
      const onDrop = vi.fn(event => event.preventDefault())
      const onDragOver = vi.fn(event => event.preventDefault())
      renderChrome({ onDrop, onDragOver })
      const target = screen.getByText(label)
      const file = new File(['%PDF-1.4'], 'paper.pdf', { type: 'application/pdf' })
      expect(fireEvent.dragOver(target, { dataTransfer: { files: [file] } })).toBe(false)
      expect(fireEvent.drop(target, { dataTransfer: { files: [file] } })).toBe(false)
      expect(onDragOver).toHaveBeenCalledTimes(1)
      expect(onDrop).toHaveBeenCalledTimes(1)
      expect(onDrop.mock.calls[0][0].dataTransfer.files).toEqual([file])
    },
  )

  it('renders streamlined 2-row chrome and a single unified evidence status pill', async () => {
    const navigationResult: PdfViewerNavigationResult = {
      status: 'matched',
      strategy: 'exact-quote',
      locatorQuality: 'exact_quote',
      degraded: false,
      mode: 'select',
      documentId: 'doc-1',
      quote: 'evidence quote',
      pageHints: [3],
      sectionTitle: null,
      matchedQuery: 'evidence quote',
      matchedPage: 3,
      matchesTotal: 1,
      currentMatch: 1,
      attemptedQueries: ['evidence quote'],
      note: 'Localized exact quote on page 3.',
    }

    renderChrome({
      activeDocument: paperDocument,
      activeFile: paperDocument.files[0]!,
      status: 'ready',
      variant: 'curation',
      viewerSrc: '/pdfjs/web/viewer.html?file=/documents/doc-1/viewer',
      navigationResult,
      navigationBannerMessage: 'Localized exact quote on page 3.',
    })

    expect(screen.getByTestId('pdf-viewer-header-row')).toBeInTheDocument()
    expect(screen.getByTestId('pdf-viewer-controls-row')).toBeInTheDocument()
    expect(screen.getByText('paper.pdf')).toBeInTheDocument()
    expect(screen.queryByText('Document viewer')).not.toBeInTheDocument()
    expect(screen.queryByText('Selection sync')).not.toBeInTheDocument()
    expect(screen.queryByText('Hover sync')).not.toBeInTheDocument()
    expect(screen.queryByText('Page 3')).not.toBeInTheDocument()
    expect(screen.queryByText('Localized exact quote on page 3.')).not.toBeInTheDocument()
    expect(screen.queryByText(/12 pages/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Serving from/)).not.toBeInTheDocument()

    const statusPill = screen.getByTestId('pdf-evidence-status-pill')
    expect(statusPill).toHaveAttribute('role', 'status')
    expect(statusPill).toHaveAttribute('data-status-tone', 'success')
    expect(statusPill).toHaveTextContent('Exact quote · p.3')
    expect(statusPill).toHaveAttribute(
      'aria-label',
      'Exact quote · p.3. Localized exact quote on page 3.',
    )

    fireEvent.mouseOver(statusPill)
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Localized exact quote on page 3.')

    expect(screen.getByRole('button', { name: 'Previous PDF page' })).toBeInTheDocument()
    expect(screen.getByText('1 / 12')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom out' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom in' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic zoom' })).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Find in PDF' })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'PDF drop zone' })).not.toBeInTheDocument()
    expect(screen.queryByTestId('pdf-evidence-passage-controls')).not.toBeInTheDocument()
    expect(screen.getByTitle('PDF Viewer')).toHaveStyle({ pointerEvents: 'auto' })
  })

  it('renders passage cycling controls for multi-fragment evidence and wires previous/next callbacks', () => {
    const onPreviousEvidencePassage = vi.fn()
    const onNextEvidencePassage = vi.fn()
    const navigationResult: PdfViewerNavigationResult = {
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'exact_quote',
      degraded: false,
      mode: 'select',
      documentId: 'doc-1',
      quote: 'frag 1\n\nfrag 2',
      pageHints: [1],
      sectionTitle: 'Abstract',
      matchedQuery: 'frag 1',
      matchedPage: 1,
      matchesTotal: 1,
      currentMatch: 1,
      attemptedQueries: ['frag 1'],
      note: 'Passage 1 of 5: Localized the quote with RapidFuzz.',
      passageIndex: 1,
      passageCount: 5,
    }

    renderChrome({
      activeDocument: paperDocument,
      activeFile: paperDocument.files[0]!,
      status: 'ready',
      navigationResult,
      navigationBannerMessage: navigationResult.note,
      evidencePassageIndex: 1,
      evidencePassageCount: 5,
      onPreviousEvidencePassage,
      onNextEvidencePassage,
    })

    const passageGroup = screen.getByRole('group', { name: 'Evidence passages' })
    expect(passageGroup).toBe(screen.getByTestId('pdf-evidence-passage-controls'))
    expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 5')
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.1')

    fireEvent.click(screen.getByRole('button', { name: 'Previous evidence passage' }))
    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))

    expect(onPreviousEvidencePassage).toHaveBeenCalledTimes(1)
    expect(onNextEvidencePassage).toHaveBeenCalledTimes(1)
  })

  it('omits page suffix in the evidence status pill when matchedPage is null and keeps degraded alert', () => {
    const onDismissNavigationResult = vi.fn()
    const navigationResult: PdfViewerNavigationResult = {
      status: 'document-fallback',
      strategy: 'document',
      locatorQuality: 'document_only',
      degraded: true,
      mode: 'hover',
      documentId: 'doc-1',
      quote: 'evidence quote',
      pageHints: [],
      sectionTitle: null,
      matchedQuery: null,
      matchedPage: null,
      matchesTotal: 0,
      currentMatch: 0,
      attemptedQueries: [],
      note: 'Evidence is document-scoped only.',
    }

    renderChrome({
      activeDocument: paperDocument,
      activeFile: paperDocument.files[0]!,
      status: 'ready',
      navigationResult,
      navigationBannerMessage: 'Evidence is document-scoped only. No precise page or text highlight is available.',
      onDismissNavigationResult,
    })

    const statusPill = screen.getByTestId('pdf-evidence-status-pill')
    expect(statusPill).toHaveAttribute('data-status-tone', 'warning')
    expect(statusPill).toHaveTextContent(/^Document only$/)
    expect(statusPill).not.toHaveTextContent('p.')
    expect(screen.queryByText('Hover sync')).not.toBeInTheDocument()

    const alert = screen.getByRole('alert')
    expect(alert).toHaveTextContent(
      'Evidence is document-scoped only. No precise page or text highlight is available.',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(onDismissNavigationResult).toHaveBeenCalledTimes(1)
  })

  it('wires curator PDF toolbar controls and search keyboard shortcuts to callbacks', () => {
    const onPreviousPage = vi.fn()
    const onNextPage = vi.fn()
    const onZoomOut = vi.fn()
    const onZoomIn = vi.fn()
    const onZoomAuto = vi.fn()
    const onSearchQueryChange = vi.fn()
    const onSearchNext = vi.fn()
    const onSearchPrevious = vi.fn()

    renderChrome({
      activeDocument: paperDocument,
      activeFile: paperDocument.files[0]!,
      status: 'ready',
      currentPage: 3,
      searchQuery: 'kinase',
      searchCurrent: 1,
      searchTotal: 4,
      onPreviousPage,
      onNextPage,
      onZoomOut,
      onZoomIn,
      onZoomAuto,
      onSearchQueryChange,
      onSearchNext,
      onSearchPrevious,
    })

    expect(screen.getByText('1 / 4')).toBeInTheDocument()

    const searchInput = screen.getByRole('textbox', { name: 'Find in PDF' })
    fireEvent.click(screen.getByRole('button', { name: 'Previous PDF page' }))
    fireEvent.click(screen.getByRole('button', { name: 'Next PDF page' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    fireEvent.click(screen.getByRole('button', { name: 'Automatic zoom' }))
    fireEvent.change(searchInput, {
      target: { value: 'variant' },
    })
    fireEvent.keyDown(searchInput, { key: 'Enter' })
    fireEvent.keyDown(searchInput, { key: 'Enter', shiftKey: true })
    fireEvent.click(screen.getByRole('button', { name: 'Next PDF search match' }))
    fireEvent.click(screen.getByRole('button', { name: 'Previous PDF search match' }))

    expect(onPreviousPage).toHaveBeenCalledTimes(1)
    expect(onNextPage).toHaveBeenCalledTimes(1)
    expect(onZoomOut).toHaveBeenCalledTimes(1)
    expect(onZoomIn).toHaveBeenCalledTimes(1)
    expect(onZoomAuto).toHaveBeenCalledTimes(1)
    expect(onSearchQueryChange).toHaveBeenCalledWith('variant')
    expect(onSearchNext).toHaveBeenCalledTimes(2)
    expect(onSearchPrevious).toHaveBeenCalledTimes(2)
  })

  it('renders the screen-reader file announcement at 1px x 1px rather than 100%', () => {
    renderChrome({ fileAnnouncement: 'Opened supplement.txt' })

    const announcement = screen.getByTestId('viewer-file-announcement')
    const computed = window.getComputedStyle(announcement)

    expect(announcement).toHaveTextContent('Opened supplement.txt')
    expect(computed.position).toBe('absolute')
    expect(computed.width).toBe('1px')
    expect(computed.height).toBe('1px')
    expect(computed.width).not.toBe('100%')
    expect(computed.height).not.toBe('100%')
  })

  it.each([
    {
      mode: 'dark' as const,
      expectedPaperBg: 'rgb(27, 33, 43)',
      expectedCanvasBg: 'rgb(15, 18, 23)',
    },
    {
      mode: 'light' as const,
      expectedPaperBg: 'rgb(255, 255, 255)',
      expectedCanvasBg: 'rgb(246, 249, 252)',
    },
  ])(
    'uses canonical theme.palette surfaces in $mode mode without bespoke dark-navy hex colors',
    ({ mode, expectedPaperBg, expectedCanvasBg }) => {
      const appTheme = createAppTheme(mode)
      const { container } = render(
        <ThemeProvider theme={appTheme}>
          <PdfViewerChrome
            {...buildChromeProps({
              activeDocument: paperDocument,
              activeFile: paperDocument.files[0]!,
              status: 'ready',
              viewerSrc: '/pdfjs/web/viewer.html?file=/documents/doc-1/viewer',
              variant: 'curation',
            })}
          />
        </ThemeProvider>,
      )

      const rootPaper = container.firstElementChild as HTMLElement
      const rootStyle = window.getComputedStyle(rootPaper)
      expect(rootStyle.backgroundColor).toBe(expectedPaperBg)
      expect(rootStyle.backgroundColor).not.toBe('rgb(7, 21, 36)')

      const iframe = screen.getByTitle('PDF Viewer')
      const iframeStyle = window.getComputedStyle(iframe)
      expect(iframeStyle.backgroundColor).toBe(expectedCanvasBg)
      expect(iframeStyle.backgroundColor).not.toBe('rgb(3, 10, 19)')
      expect(iframeStyle.backgroundColor).not.toBe('rgb(238, 243, 248)')
    },
  )
})
