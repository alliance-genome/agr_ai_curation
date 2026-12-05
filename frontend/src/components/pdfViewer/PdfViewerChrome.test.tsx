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

const renderChrome = (overrides: Partial<Parameters<typeof PdfViewerChrome>[0]> = {}) => {
  const props: Parameters<typeof PdfViewerChrome>[0] = {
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
  }

  return render(<PdfViewerChrome {...props} />)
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

  it('renders document and navigation chrome for an active document', () => {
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
      note: 'Matched exact quote.',
    }

    renderChrome({
      activeDocument: paperDocument,
      activeFile: paperDocument.files[0]!,
      status: 'ready',
      viewerSrc: '/pdfjs/web/viewer.html?file=/documents/doc-1/viewer',
      navigationResult,
      navigationBannerMessage: 'Exact quote matched.',
    })

    expect(screen.getByText('paper.pdf')).toBeInTheDocument()
    expect(screen.queryByText(/12 pages/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Serving from/)).not.toBeInTheDocument()
    expect(screen.getByText('Exact quote')).toBeInTheDocument()
    expect(screen.getByText('Selection sync')).toBeInTheDocument()
    expect(screen.getByText('Page 3')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Previous PDF page' })).toBeInTheDocument()
    expect(screen.getByText('1 / 12')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom out' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom in' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Automatic zoom' })).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Find in PDF' })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'PDF drop zone' })).not.toBeInTheDocument()
    expect(screen.getByTitle('PDF Viewer')).toHaveStyle({ pointerEvents: 'auto' })
  })

  it('wires curator PDF toolbar controls to callbacks', () => {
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

    fireEvent.click(screen.getByRole('button', { name: 'Previous PDF page' }))
    fireEvent.click(screen.getByRole('button', { name: 'Next PDF page' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    fireEvent.click(screen.getByRole('button', { name: 'Automatic zoom' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Find in PDF' }), {
      target: { value: 'variant' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Next PDF search match' }))
    fireEvent.click(screen.getByRole('button', { name: 'Previous PDF search match' }))

    expect(onPreviousPage).toHaveBeenCalledTimes(1)
    expect(onNextPage).toHaveBeenCalledTimes(1)
    expect(onZoomOut).toHaveBeenCalledTimes(1)
    expect(onZoomIn).toHaveBeenCalledTimes(1)
    expect(onZoomAuto).toHaveBeenCalledTimes(1)
    expect(onSearchQueryChange).toHaveBeenCalledWith('variant')
    expect(onSearchNext).toHaveBeenCalledTimes(1)
    expect(onSearchPrevious).toHaveBeenCalledTimes(1)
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

  it('uses theme-matched light surfaces for the curation variant in light mode', () => {
    const lightTheme = createAppTheme('light')
    const { container } = render(
      <ThemeProvider theme={lightTheme}>
        <PdfViewerChrome
          activeDocument={paperDocument}
          activeFile={paperDocument.files[0]!}
          fileAnnouncement=""
          idleNotice={null}
          onSelectFile={vi.fn()}
          textNavigation={null}
          onTextNavigationResult={vi.fn()}
          onDismissNavigationResult={vi.fn()}
          status="ready"
          error={null}
          retryKey={0}
          viewerSrc="/pdfjs/web/viewer.html?file=/documents/doc-1/viewer"
          iframeRef={createRef<HTMLIFrameElement>()}
          navigationResult={null}
          navigationBannerMessage={null}
          dragActive={false}
          uploadInFlight={false}
          dropError={null}
          uploadDialog={defaultUploadDialog}
          currentPage={1}
          zoomLevel={100}
          searchQuery=""
          searchCurrent={null}
          searchTotal={null}
          searchNotFound={false}
          variant="curation"
          onDragEnter={vi.fn()}
          onDragOver={vi.fn()}
          onDragLeave={vi.fn()}
          onDrop={vi.fn()}
          onRetry={vi.fn()}
          onCloseUploadDialog={vi.fn()}
          onPreviousPage={vi.fn()}
          onNextPage={vi.fn()}
          onZoomOut={vi.fn()}
          onZoomIn={vi.fn()}
          onZoomAuto={vi.fn()}
          onSearchQueryChange={vi.fn()}
          onSearchNext={vi.fn()}
          onSearchPrevious={vi.fn()}
        />
      </ThemeProvider>,
    )

    const rootPaper = container.firstElementChild as HTMLElement
    const rootStyle = window.getComputedStyle(rootPaper)
    expect(rootStyle.backgroundColor).not.toBe('rgb(7, 21, 36)')
    expect(rootStyle.backgroundColor).toBe('rgb(255, 255, 255)')

    const heading = screen.getByText('Document viewer')
    const headingStyle = window.getComputedStyle(heading)
    expect(headingStyle.fontWeight).toBe('600')
    expect(headingStyle.color).not.toBe('rgba(255, 255, 255, 0.92)')

    const iframe = screen.getByTitle('PDF Viewer')
    const iframeStyle = window.getComputedStyle(iframe)
    expect(iframeStyle.backgroundColor).not.toBe('rgb(3, 10, 19)')
    expect(iframeStyle.backgroundColor).toBe('rgb(238, 243, 248)')
  })
})
