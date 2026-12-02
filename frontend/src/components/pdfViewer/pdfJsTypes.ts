import type { PDFDocumentProxy } from 'pdfjs-dist'
import type { PDFViewer } from 'pdfjs-dist/types/web/pdf_viewer'

/** The generic PDF.js viewer exposes its application on the iframe window. */
declare global {
  interface Window {
    PDFViewerApplication?: PdfJsApplication
  }
}

export interface PdfJsEvent {
  source?: unknown
  pageNumber?: number
  pageIndex?: number
  scale?: number
  rawQuery?: string | string[]
  state?: number
  matchesCount?: { current: number; total: number }
}

export interface PdfJsFindRequest {
  source: string
  type: string
  query: string
  caseSensitive: boolean
  entireWord: boolean
  highlightAll: boolean
  findPrevious: boolean
  matchDiacritics: boolean
}

interface PdfJsEventBus {
  on(name: string, listener: (event: PdfJsEvent) => void): void
  off(name: string, listener: (event: PdfJsEvent) => void): void
  dispatch(name: 'find', payload: PdfJsFindRequest): void
  dispatch(name: 'findbarclose', payload: { source: string }): void
}

export interface PdfJsPageView {
  div: HTMLElement
  textLayer?: {
    highlighter: {
      textDivs: Array<HTMLElement | Text> | null
      textContentItemsStr: string[] | null
    } | null
  } | null
}

export interface PdfJsApplication {
  eventBus: PdfJsEventBus
  findController?: {
    selected?: { pageIdx: number; matchIdx: number }
    state?: { query: string | string[] } | null
    pageMatches?: number[][]
    pageMatchesLength?: number[][]
    _pageContents?: string[]
  }
  pdfViewer?: Pick<PDFViewer,
    'currentPageNumber' | 'currentScale' | 'currentScaleValue' | 'pagesCount'
    | 'previousPage' | 'nextPage' | 'increaseScale' | 'decreaseScale'
  > & {
    pdfDocument?: PDFDocumentProxy | null
    getPageView(index: number): PdfJsPageView | undefined
  }
  pdfDocument?: PDFDocumentProxy | null
  page?: number
  appConfig?: { viewerContainer?: HTMLElement }
}
