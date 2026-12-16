import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '../../test/test-utils'
import type { EvidenceNavigationCommand } from '@/features/curation/evidence'
import {
  buildNavigationCommandFromChatEvidenceRecord,
  buildNavigationCommandFromCurationEvidenceRecord,
  buildNavigationCommandFromEnvelopeEvidenceProjection,
} from '@/features/curation/evidence/navigationSourceAdapters'
import {
  fuzzyMatchPdfEvidenceQuote,
  type PdfEvidenceFuzzyMatchRequest,
  type PdfEvidenceFuzzyMatchResult,
} from '@/features/curation/services/pdfEvidenceMatcherService'
import PdfViewer, {
  buildEvidenceSpikeQuoteCandidates,
  buildEvidenceSpikeSectionCandidates,
  findExpandedEvidenceQueryFromPageText,
  normalizeEvidenceSpikeText,
  normalizeEvidenceSpikePageHints,
  type PdfEvidenceSpikeInput,
} from './PdfViewer'
import {
  HOME_PDF_VIEWER_OWNER,
  dispatchPDFViewerDocumentCleared,
  dispatchPDFViewerNavigateEvidence,
  showPaperFilesInViewer,
  onPDFViewerEvidenceAnchorSelected,
} from './pdfEvents'
import type { PdfJsEvent, PdfJsFindRequest, PdfJsPageView } from './pdfJsTypes'
import { joinPdfJsTextContentItems, waitForTextLayerMatch } from './pdfEvidenceNavigation'
import { MAIN_FILE_ID, singleMainPdfFile } from './viewerFilesFixtures'
import {
  buildNormalizedTextSourceMap,
  sanitizeEvidenceSearchText,
} from './textNormalization'

vi.mock('@/features/curation/services/pdfEvidenceMatcherService', () => ({
  fuzzyMatchPdfEvidenceQuote: vi.fn(),
}))

interface MockFindResponse {
  state: number
  total: number
  current: number
  pageIdx: number | null
  dispatchDelayMs?: number
  pageMatches?: number[]
  pageMatchesLength?: number[]
  viewerPageNumber?: number | null
  delayedSelection?: {
    pageIdx?: number | null
    viewerPageNumber?: number | null
    delayMs?: number
  }
  lateCount?: {
    total: number
    current: number
    delayMs?: number
  }
}

interface MockPageSpec {
  pageNumber: number
  textSegments: string[]
  pageContents?: string
}

class MockPdfEventBus {
  listeners = new Map<string, Set<(event: PdfJsEvent) => void>>()
  findQueries: string[] = []
  findDispatches: Array<{ query: string; pageBeforeDispatch: number }> = []
  findbarCloseCount = 0

  constructor(
    private readonly onFind: (query: string) => MockFindResponse,
    private readonly getCurrentPage: () => number,
    private readonly setCurrentPage: (pageNumber: number) => void,
    private readonly findController: {
      selected: { pageIdx: number; matchIdx: number }
      pageMatches: number[][]
      pageMatchesLength: number[][]
      _pageContents: string[]
    },
    private readonly getPageContents: (pageIdx: number) => string,
    private readonly renderNativeSelection: (pageIdx: number | null, matchIdx: number | null) => void,
    private readonly clearNativeSelection: () => void,
  ) {}

  on(eventName: string, handler: (event: PdfJsEvent) => void) {
    const handlers = this.listeners.get(eventName) ?? new Set()
    handlers.add(handler)
    this.listeners.set(eventName, handlers)
  }

  off(eventName: string, handler: (event: PdfJsEvent) => void) {
    this.listeners.get(eventName)?.delete(handler)
  }

  dispatch(...[eventName, payload]:
    | ['find', PdfJsFindRequest]
    | ['findbarclose' | 'updatetextlayermatches', PdfJsEvent]
  ) {
    if (eventName === 'findbarclose') {
      this.findbarCloseCount += 1
      this.findController.selected.pageIdx = -1
      this.findController.selected.matchIdx = -1
      this.clearNativeSelection()
      return
    }

    if (eventName !== 'find') {
      const eventPayload = eventName === 'updatetextlayermatches'
        ? {
            source: payload?.source ?? this.findController,
            ...payload,
          }
        : payload
      for (const handler of this.listeners.get(eventName) ?? []) {
        handler(eventPayload)
      }
      return
    }

    this.findDispatches.push({
      query: payload.query,
      pageBeforeDispatch: this.getCurrentPage(),
    })
    const response = this.onFind(payload.query)
    this.findQueries.push(payload.query)

    if (response.pageIdx !== null && response.pageIdx >= 0) {
      const inferredRanges = inferMockQueryMatchRanges(
        this.getPageContents(response.pageIdx),
        payload.query,
      )
      this.findController.pageMatches[response.pageIdx] = response.pageMatches ?? inferredRanges.pageMatches
      this.findController.pageMatchesLength[response.pageIdx] = response.pageMatchesLength ?? inferredRanges.pageMatchesLength
    }

    const applySelection = (selection: {
      pageIdx?: number | null
      viewerPageNumber?: number | null
    }) => {
      const pageIdx = selection.pageIdx ?? null
      const pageMatchCount = pageIdx !== null
        ? (this.findController.pageMatches[pageIdx]?.length ?? 0)
        : 0
      this.findController.selected.pageIdx = pageIdx ?? -1
      this.findController.selected.matchIdx = pageIdx !== null
        ? Math.min(Math.max(response.current - 1, 0), Math.max(pageMatchCount - 1, 0))
        : -1
      if (pageIdx !== null) {
        this.setCurrentPage(pageIdx + 1)
      } else if (typeof selection.viewerPageNumber === 'number' && selection.viewerPageNumber >= 1) {
        this.setCurrentPage(selection.viewerPageNumber)
      }

      this.renderNativeSelection(
        pageIdx,
        pageIdx !== null ? this.findController.selected.matchIdx : null,
      )

      for (const handler of this.listeners.get('updatetextlayermatches') ?? []) {
        handler({
          source: this.findController,
          pageIndex: pageIdx ?? -1,
        })
      }
    }

    const emitCount = (current: number, total: number) => {
      for (const handler of this.listeners.get('updatefindmatchescount') ?? []) {
        handler({
          source: this.findController,
          matchesCount: {
            current,
            total,
          },
        })
      }
    }

    const emitFindResponse = () => {
      applySelection({
        pageIdx: response.pageIdx,
        viewerPageNumber: response.viewerPageNumber,
      })

      if (response.delayedSelection) {
        window.setTimeout(() => {
          applySelection(response.delayedSelection ?? {})
        }, response.delayedSelection.delayMs ?? 25)
      }

      for (const handler of this.listeners.get('updatefindcontrolstate') ?? []) {
        handler({
          source: this.findController,
          state: response.state,
          matchesCount: {
            current: response.current,
            total: response.total,
          },
          rawQuery: payload.query,
        })
      }

      if (response.lateCount) {
        window.setTimeout(() => {
          emitCount(response.lateCount?.current ?? response.current, response.lateCount?.total ?? response.total)
        }, response.lateCount.delayMs ?? 25)
        return
      }

      emitCount(response.current, response.total)
    }

    if (typeof response.dispatchDelayMs === 'number' && response.dispatchDelayMs > 0) {
      window.setTimeout(emitFindResponse, response.dispatchDelayMs)
      return
    }

    emitFindResponse()
  }
}

const createMockRect = (left: number, top: number, width: number, height: number): DOMRect => {
  return {
    x: left,
    y: top,
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
    toJSON: () => ({}),
  } as DOMRect
}

const getSourceCodeUnitLength = (value: string, index: number): number => {
  const codePoint = value.codePointAt(index)
  return codePoint !== undefined && codePoint > 0xffff ? 2 : 1
}

const stripCombiningMarks = (value: string): string => value.replace(/\p{M}+/gu, '')

const buildFoldedTextSourceMap = (
  value: string,
): {
  text: string
  sourceIndices: number[]
} => {
  const baseSourceMap = buildNormalizedTextSourceMap(value)
  const text: string[] = []
  const sourceIndices: number[] = []

  for (let index = 0; index < baseSourceMap.text.length; index += 1) {
    const sourceIndex = baseSourceMap.sourceIndices[index]
    if (sourceIndex === undefined) {
      continue
    }

    const foldedChunk = stripCombiningMarks(baseSourceMap.text[index]?.normalize('NFD') ?? '')
    for (const character of foldedChunk) {
      text.push(character)
      sourceIndices.push(sourceIndex)
    }
  }

  return {
    text: text.join(''),
    sourceIndices,
  }
}

const inferMockQueryMatchRanges = (
  rawText: string,
  query: string,
): {
  pageMatches: number[]
  pageMatchesLength: number[]
} => {
  const normalizedQuery = normalizeEvidenceSpikeText(query)
  const sourceMap = buildNormalizedTextSourceMap(rawText)
  const normalizedPageText = sourceMap.text.toLocaleLowerCase()
  const normalizedCandidate = normalizedQuery.toLocaleLowerCase()

  if (!normalizedPageText || !normalizedCandidate) {
    return {
      pageMatches: [],
      pageMatchesLength: [],
    }
  }

  const pageMatches: number[] = []
  const pageMatchesLength: number[] = []
  let searchStart = 0

  while (searchStart <= normalizedPageText.length - normalizedCandidate.length) {
    const matchIndex = normalizedPageText.indexOf(normalizedCandidate, searchStart)
    if (matchIndex < 0) {
      break
    }

    const rawStart = sourceMap.sourceIndices[matchIndex]
    const rawEnd = sourceMap.sourceIndices[matchIndex + normalizedCandidate.length - 1]
    if (rawStart !== undefined && rawEnd !== undefined) {
      pageMatches.push(rawStart)
      pageMatchesLength.push((rawEnd + getSourceCodeUnitLength(rawText, rawEnd)) - rawStart)
    }

    searchStart = matchIndex + normalizedCandidate.length
  }

  return {
    pageMatches,
    pageMatchesLength,
  }
}

const joinMockPageRawText = (page: MockPageSpec): string => {
  if (typeof page.pageContents === 'string') {
    return page.pageContents
  }

  return page.textSegments.join('')
}

const findMockPageRange = (
  rawText: string,
  query: string,
): {
  rawStart: number
  rawEndExclusive: number
  query: string
} | null => {
  const normalizedQuery = normalizeEvidenceSpikeText(sanitizeEvidenceSearchText(query)).toLocaleLowerCase()
  if (!normalizedQuery) {
    return null
  }

  const sourceMaps = [
    buildNormalizedTextSourceMap(rawText),
    buildFoldedTextSourceMap(rawText),
  ]
  const normalizedQueries = [
    normalizedQuery,
    stripCombiningMarks(normalizedQuery.normalize('NFD')),
  ]

  for (let index = 0; index < sourceMaps.length; index += 1) {
    const sourceMap = sourceMaps[index]
    const candidateQuery = normalizedQueries[index]
    const normalizedPageText = sourceMap.text.toLocaleLowerCase()
    const normalizedMatchIndex = normalizedPageText.indexOf(candidateQuery)
    if (normalizedMatchIndex < 0) {
      continue
    }

    const rawStart = sourceMap.sourceIndices[normalizedMatchIndex]
    const rawEndIndex = sourceMap.sourceIndices[normalizedMatchIndex + candidateQuery.length - 1]
    if (rawStart === undefined || rawEndIndex === undefined) {
      continue
    }

    const rawEndExclusive = rawEndIndex + getSourceCodeUnitLength(rawText, rawEndIndex)
    return {
      rawStart,
      rawEndExclusive,
      query: rawText.slice(rawStart, rawEndExclusive),
    }
  }

  return null
}

const buildMockFuzzyMatchResponse = (
  request: PdfEvidenceFuzzyMatchRequest,
): PdfEvidenceFuzzyMatchResult => {
  const normalizedQuote = normalizeEvidenceSpikeText(
    sanitizeEvidenceSearchText(request.quote),
  ).toLocaleLowerCase()

  if (!normalizedQuote) {
    return {
      found: false,
      strategy: 'none',
      score: 0,
      matchedPage: null,
      matchedQuery: null,
      matchedRange: null,
      fullQuery: null,
      pageRanges: [],
      crossPage: false,
      note: 'No quote text was provided for fuzzy PDF evidence matching.',
    }
  }

  const hintedPages = new Set(request.pageHints ?? [])
  const rankedPages = [...request.pages].sort((left, right) => {
    const leftHint = hintedPages.has(left.pageNumber) ? 1 : 0
    const rightHint = hintedPages.has(right.pageNumber) ? 1 : 0
    return rightHint - leftHint
  })
  const candidateQueries = buildEvidenceSpikeQuoteCandidates(request.quote, {
    searchText: request.quote,
  }).map((candidate) => candidate.query)

  for (const page of rankedPages) {
    for (const candidateQuery of candidateQueries) {
      const matchedRange = findMockPageRange(page.text, candidateQuery)
      if (!matchedRange) {
        continue
      }

      const expandedQuery = findExpandedEvidenceQueryFromPageText(
        page.text,
        request.quote,
        candidateQuery,
      )?.query
      const expandedRange = expandedQuery
        ? findMockPageRange(page.text, expandedQuery)
        : null
      const effectiveRange = expandedRange ?? matchedRange
      const effectiveQuery = effectiveRange.query
      return {
        found: true,
        strategy: 'rapidfuzz-single-page',
        score: effectiveQuery.toLocaleLowerCase() === normalizedQuote ? 100 : 96,
        matchedPage: page.pageNumber,
        matchedQuery: effectiveQuery,
        matchedRange: {
          pageNumber: page.pageNumber,
          rawStart: effectiveRange.rawStart,
          rawEndExclusive: effectiveRange.rawEndExclusive,
          query: effectiveRange.query,
        },
        fullQuery: effectiveQuery,
        pageRanges: [{
          pageNumber: page.pageNumber,
          rawStart: effectiveRange.rawStart,
          rawEndExclusive: effectiveRange.rawEndExclusive,
          query: effectiveRange.query,
        }],
        crossPage: false,
        note: 'Localized quote text against PDF.js page text using RapidFuzz.',
      }
    }
  }

  for (const page of rankedPages) {
    const matchedRange = findMockPageRange(page.text, request.quote)
    if (matchedRange) {
      return {
        found: true,
        strategy: 'rapidfuzz-single-page',
        score: 100,
        matchedPage: page.pageNumber,
        matchedQuery: request.quote,
        matchedRange: {
          pageNumber: page.pageNumber,
          rawStart: matchedRange.rawStart,
          rawEndExclusive: matchedRange.rawEndExclusive,
          query: matchedRange.query,
        },
        fullQuery: request.quote,
        pageRanges: [{
          pageNumber: page.pageNumber,
          rawStart: matchedRange.rawStart,
          rawEndExclusive: matchedRange.rawEndExclusive,
          query: matchedRange.query,
        }],
        crossPage: false,
        note: 'Localized quote text against PDF.js page text using RapidFuzz.',
      }
    }
  }

  for (let pageIndex = 0; pageIndex < rankedPages.length - 1; pageIndex += 1) {
    const currentPage = rankedPages[pageIndex]
    const nextPage = rankedPages[pageIndex + 1]
    if (nextPage.pageNumber !== currentPage.pageNumber + 1) {
      continue
    }

    const stitchedText = `${currentPage.text} ${nextPage.text}`.trim()
    const stitchedRange = findMockPageRange(stitchedText, request.quote)
    if (!stitchedRange) {
      continue
    }

    const anchorLength = currentPage.text.length
    const anchorRawStart = Math.min(stitchedRange.rawStart, anchorLength)
    const anchorRawEndExclusive = Math.min(stitchedRange.rawEndExclusive, anchorLength)
    const nextRawStart = Math.max(0, stitchedRange.rawStart - (anchorLength + 1))
    const nextRawEndExclusive = Math.max(0, stitchedRange.rawEndExclusive - (anchorLength + 1))
    const pageRanges = [
      {
        pageNumber: currentPage.pageNumber,
        rawStart: anchorRawStart,
        rawEndExclusive: anchorRawEndExclusive,
        query: currentPage.text.slice(anchorRawStart, anchorRawEndExclusive),
      },
      {
        pageNumber: nextPage.pageNumber,
        rawStart: nextRawStart,
        rawEndExclusive: nextRawEndExclusive,
        query: nextPage.text.slice(nextRawStart, nextRawEndExclusive),
      },
    ].filter((range) => range.rawEndExclusive > range.rawStart)

    if (pageRanges.length === 0) {
      continue
    }

    return {
      found: true,
      strategy: 'rapidfuzz-stitched-page',
      score: 92,
      matchedPage: currentPage.pageNumber,
      matchedQuery: pageRanges[0]?.query ?? null,
      matchedRange: pageRanges[0]
        ? {
            pageNumber: pageRanges[0].pageNumber,
            rawStart: pageRanges[0].rawStart,
            rawEndExclusive: pageRanges[0].rawEndExclusive,
            query: pageRanges[0].query,
          }
        : null,
      fullQuery: stitchedRange.query,
      pageRanges,
      crossPage: pageRanges.length > 1,
      note: 'Localized quote text against stitched PDF.js page text using RapidFuzz.',
    }
  }

  return {
    found: false,
    strategy: 'rapidfuzz-single-page',
    score: 0,
    matchedPage: null,
    matchedQuery: null,
    matchedRange: null,
    fullQuery: null,
    pageRanges: [],
    crossPage: false,
    note: 'No fuzzy quote match was found in the mock PDF.js page text corpus.',
  }
}

const installMockPdfViewer = ({
  onFind,
  pages,
}: {
  onFind: (query: string) => MockFindResponse
  pages: MockPageSpec[]
}) => {
  const iframe = screen.getByTitle('PDF Viewer') as HTMLIFrameElement
  const iframeDocument = document.implementation.createHTMLDocument('pdf-viewer-iframe')
  const findController = {
    selected: {
      pageIdx: -1,
      matchIdx: -1,
    },
    pageMatches: [] as number[][],
    pageMatchesLength: [] as number[][],
    _pageContents: [] as string[],
  }

  let currentPageNumber = 1
  const pageViews = new Map<number, PdfJsPageView & {
    viewport: { convertToViewportRectangle: (coords: number[]) => number[] }
  }>()
  const textLayers = new Map<number, HTMLElement>()
  const textNodeLayouts = new WeakMap<Text, { rect: DOMRect; charWidth: number }>()
  const pageTextDivs = new Map<number, Array<HTMLElement | Text>>()
  const pageTextContentItems = new Map<number, string[]>()

  const appendTextSegment = (pageNumber: number, segment: string) => {
    const textLayer = textLayers.get(pageNumber)
    if (!textLayer) {
      throw new Error(`Missing text layer for page ${pageNumber}`)
    }

    const pageIndex = pageNumber - 1
    const segmentIndex = pageTextDivs.get(pageNumber)?.length ?? 0
    const span = iframeDocument.createElement('span')
    span.textContent = segment
    const spanRect = createMockRect(
      32,
      (pageIndex * 900) + 48 + (segmentIndex * 28),
      Math.max(60, segment.length * 5),
      20,
    )
    span.getBoundingClientRect = () => spanRect
    const textNode = span.firstChild as Text | null
    if (textNode) {
      textNodeLayouts.set(textNode, {
        rect: spanRect,
        charWidth: segment.length > 0 ? spanRect.width / segment.length : spanRect.width,
      })
    }
    textLayer.appendChild(span)
    const textDivs = pageTextDivs.get(pageNumber) ?? []
    textDivs.push(span)
    pageTextDivs.set(pageNumber, textDivs)
    const textItems = pageTextContentItems.get(pageNumber) ?? []
    textItems.push(segment)
    pageTextContentItems.set(pageNumber, textItems)
  }

  const clearNativeSelection = () => {
    iframeDocument.querySelectorAll('.highlight.selected').forEach((node) => node.remove())
  }

  const renderNativeSelection = (pageIdx: number | null, matchIdx: number | null) => {
    clearNativeSelection()
    if (pageIdx === null || matchIdx === null || matchIdx < 0) {
      return
    }

    const pageNumber = pageIdx + 1
    const textLayer = textLayers.get(pageNumber)
    const textDivs = pageTextDivs.get(pageNumber) ?? []
    const textItems = pageTextContentItems.get(pageNumber) ?? []
    const rawStart = findController.pageMatches[pageIdx]?.[matchIdx]
    const rawLength = findController.pageMatchesLength[pageIdx]?.[matchIdx]
    if (!textLayer || typeof rawStart !== 'number' || typeof rawLength !== 'number' || rawLength <= 0) {
      return
    }

    const rawEndExclusive = rawStart + rawLength
    let cumulativeOffset = 0

    textDivs.forEach((container, index) => {
      const itemText = textItems[index] ?? ''
      const itemStart = cumulativeOffset
      const itemEndExclusive = itemStart + itemText.length
      cumulativeOffset = itemEndExclusive
      if (itemText.length === 0 || rawStart >= itemEndExclusive || rawEndExclusive <= itemStart) {
        return
      }

      const localStart = Math.max(0, rawStart - itemStart)
      const localEndExclusive = Math.min(itemText.length, rawEndExclusive - itemStart)
      const textNode = container.firstChild as Text | null
      const layout = textNode ? textNodeLayouts.get(textNode) : null
      if (!layout || localStart >= localEndExclusive) {
        return
      }

      const highlight = iframeDocument.createElement('span')
      highlight.className = 'highlight selected'
      highlight.textContent = itemText.slice(localStart, localEndExclusive)
      highlight.getBoundingClientRect = () => createMockRect(
        layout.rect.left + (localStart * layout.charWidth),
        layout.rect.top,
        (localEndExclusive - localStart) * layout.charWidth,
        layout.rect.height,
      )
      textLayer.appendChild(highlight)
    })
  }

  pages.forEach((page, pageIndex) => {
    pageTextDivs.set(page.pageNumber, [])
    pageTextContentItems.set(page.pageNumber, [])
    const pageTop = pageIndex * 900
    const pageDiv = iframeDocument.createElement('div')
    pageDiv.className = 'page'
    pageDiv.dataset.pageNumber = String(page.pageNumber)
    pageDiv.getBoundingClientRect = () => createMockRect(0, pageTop, 640, 840)

    const textLayer = iframeDocument.createElement('div')
    textLayer.className = 'textLayer'
    textLayers.set(page.pageNumber, textLayer)

    page.textSegments.forEach((segment) => {
      appendTextSegment(page.pageNumber, segment)
    })

    pageDiv.appendChild(textLayer)
    iframeDocument.body.appendChild(pageDiv)

    pageViews.set(page.pageNumber, {
      div: pageDiv,
      viewport: {
        convertToViewportRectangle: (coords: number[]) => coords,
      },
      textLayer: {
        highlighter: {
          textDivs: pageTextDivs.get(page.pageNumber) ?? [],
          textContentItemsStr: pageTextContentItems.get(page.pageNumber) ?? [],
        },
      },
    })
  })

  const highestPageNumber = pages.reduce((max, page) => Math.max(max, page.pageNumber), 0)
  findController._pageContents = Array.from(
    { length: highestPageNumber },
    (_, pageIndex) => {
      const page = pages.find((candidate) => candidate.pageNumber === pageIndex + 1)
      return page ? joinMockPageRawText(page) : ''
    },
  )

  iframeDocument.createRange = (() => {
    let startNode: Text | null = null
    let endNode: Text | null = null
    let startOffset = 0
    let endOffset = 0

    const buildRangeRect = (): DOMRect | null => {
      if (!startNode || !endNode || startNode !== endNode || endOffset <= startOffset) {
        return null
      }

      const layout = textNodeLayouts.get(startNode)
      if (!layout) {
        return null
      }

      return createMockRect(
        layout.rect.left + (startOffset * layout.charWidth),
        layout.rect.top,
        (endOffset - startOffset) * layout.charWidth,
        layout.rect.height,
      )
    }

    return () => ({
      setStart(node: Node, offset: number) {
        startNode = node as Text
        startOffset = offset
      },
      setEnd(node: Node, offset: number) {
        endNode = node as Text
        endOffset = offset
      },
      getClientRects() {
        const rect = buildRangeRect()
        return rect ? [rect] : []
      },
      getBoundingClientRect() {
        return buildRangeRect() ?? createMockRect(0, 0, 0, 0)
      },
    } as unknown as Range)
  })()

  const pdfDocument = {
    numPages: highestPageNumber,
    async getPage(pageNumber: number) {
      const page = pages.find((candidate) => candidate.pageNumber === pageNumber)
      if (!page) {
        throw new Error(`Missing mock PDF page ${pageNumber}`)
      }

      return {
        async getTextContent() {
          return {
            items: page.textSegments.map((segment) => ({
              str: segment,
              hasEOL: false,
            })),
          }
        },
      }
    },
  }

  const pdfViewer = {
    get currentPageNumber() {
      return currentPageNumber
    },
    set currentPageNumber(value: number) {
      currentPageNumber = value
    },
    currentScaleValue: 'auto',
    pdfDocument,
    getPageView(pageIndex: number) {
      return pageViews.get(pageIndex + 1)
    },
  }

  const eventBus = new MockPdfEventBus(
    onFind,
    () => currentPageNumber,
    (nextPage) => {
      currentPageNumber = nextPage
    },
    findController,
    (pageIdx) => findController._pageContents[pageIdx] ?? '',
    renderNativeSelection,
    clearNativeSelection,
  )

  const pdfApp = {
    eventBus,
    findController,
    pdfViewer,
    pdfDocument,
    appConfig: {
      viewerContainer: iframeDocument.createElement('div'),
    },
  }

  Object.defineProperty(iframe, 'contentWindow', {
    configurable: true,
    value: {
      document: iframeDocument,
      PDFViewerApplication: pdfApp,
    },
  })

  return {
    iframe,
    iframeDocument,
    eventBus,
    pdfViewer,
    appendTextSegment,
    findController,
    rerenderNativeSelection: (pageIdx: number | null, matchIdx: number | null) => {
      renderNativeSelection(pageIdx, matchIdx)
    },
  }
}

const getEvidenceHighlightRects = (iframe: HTMLIFrameElement): HTMLElement[] => {
  return Array.from(
    iframe.contentWindow?.document.querySelectorAll<HTMLElement>('.pdf-evidence-highlight-rect') ?? [],
  )
}

const getNativeSelectedHighlights = (iframe: HTMLIFrameElement): HTMLElement[] => {
  return Array.from(
    iframe.contentWindow?.document.querySelectorAll<HTMLElement>('.highlight.selected') ?? [],
  )
}

const buildNavigationCommand = (
  overrides: Partial<EvidenceNavigationCommand> = {},
): EvidenceNavigationCommand => ({
  anchorId: 'anchor-1',
  fileId: MAIN_FILE_ID,
  textEvidence: { fragments: null, section: 'Results', subsection: 'Quantification' },
  anchor: {
    anchor_kind: 'snippet',
    locator_quality: 'exact_quote',
    supports_decision: 'supports',
    snippet_text: 'Exact quote from PDFX markdown',
    normalized_text: 'Exact quote from PDFX markdown',
    viewer_search_text: 'Exact quote from PDFX markdown',
    page_number: 3,
    section_title: 'Results',
    subsection_title: 'Quantification',
    chunk_ids: ['chunk-1'],
    ...overrides.anchor,
  },
  searchText: 'Exact quote from PDFX markdown',
  pageNumber: 3,
  sectionTitle: 'Results',
  mode: 'select',
  ...overrides,
})

const createSinglePageFuzzyMatchResult = (
  pageNumber: number,
  rawText: string,
  matchText: string,
  options?: {
    strategy?: PdfEvidenceFuzzyMatchResult['strategy']
    score?: number
    note?: string
    fullQuery?: string | null
    crossPage?: boolean
  },
): PdfEvidenceFuzzyMatchResult => {
  const range = findMockPageRange(rawText, matchText)
  if (!range) {
    throw new Error(`Unable to localize "${matchText}" in mock page ${pageNumber}`)
  }

  return {
    found: true,
    strategy: options?.strategy ?? 'rapidfuzz-single-page',
    score: options?.score ?? 96,
    matchedPage: pageNumber,
    matchedQuery: range.query,
    matchedRange: {
      pageNumber,
      rawStart: range.rawStart,
      rawEndExclusive: range.rawEndExclusive,
      query: range.query,
    },
    fullQuery: options?.fullQuery ?? range.query,
    pageRanges: [{
      pageNumber,
      rawStart: range.rawStart,
      rawEndExclusive: range.rawEndExclusive,
      query: range.query,
    }],
    crossPage: options?.crossPage ?? false,
    note: options?.note ?? 'Localized quote text against PDF.js page text using RapidFuzz.',
  }
}

const createCrossPageFuzzyMatchResult = (
  anchorPageNumber: number,
  anchorText: string,
  nextPageNumber: number,
  nextPageText: string,
  fullMatchText: string,
): PdfEvidenceFuzzyMatchResult => {
  const anchorRange = findMockPageRange(anchorText, anchorText)
  const nextRange = findMockPageRange(nextPageText, nextPageText)
  if (!anchorRange || !nextRange) {
    throw new Error('Unable to build mock cross-page fuzzy match result')
  }

  return {
    found: true,
    strategy: 'rapidfuzz-stitched-page',
    score: 92,
    matchedPage: anchorPageNumber,
    matchedQuery: anchorRange.query,
    matchedRange: {
      pageNumber: anchorPageNumber,
      rawStart: anchorRange.rawStart,
      rawEndExclusive: anchorRange.rawEndExclusive,
      query: anchorRange.query,
    },
    fullQuery: fullMatchText,
    pageRanges: [
      {
        pageNumber: anchorPageNumber,
        rawStart: anchorRange.rawStart,
        rawEndExclusive: anchorRange.rawEndExclusive,
        query: anchorRange.query,
      },
      {
        pageNumber: nextPageNumber,
        rawStart: nextRange.rawStart,
        rawEndExclusive: nextRange.rawEndExclusive,
        query: nextRange.query,
      },
    ],
    crossPage: true,
    note: 'Localized quote text against stitched PDF.js page text using RapidFuzz.',
  }
}

const buildDefaultPages = (): MockPageSpec[] => [
  { pageNumber: 1, textSegments: ['Introduction'] },
  { pageNumber: 2, textSegments: ['Already normalized quote text'] },
  { pageNumber: 3, textSegments: ['Exact quote from PDFX markdown', 'Results'] },
  { pageNumber: 4, textSegments: ['Results'] },
  { pageNumber: 5, textSegments: ['Raw quote with “smart” punctuation'] },
  { pageNumber: 6, textSegments: ['Discussion'] },
]

describe('PdfViewer evidence navigation', () => {
  beforeEach(() => {
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => buildMockFuzzyMatchResponse(request))
  })

  afterEach(() => {
    vi.unstubAllEnvs()
    vi.useRealTimers()
    vi.mocked(global.fetch).mockReset()
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockReset()
    delete window.__pdfViewerEvidenceSpike
    delete window.__pdfViewerEvidenceSpikeLastResult
  })

  it('preserves source text and line breaks across PDF.js marked-content items', () => {
    const glyph = { dir: 'ltr', transform: [1, 0, 0, 1, 0, 0], width: 1, height: 1, fontName: 'F1' }
    expect(joinPdfJsTextContentItems({
      lang: null,
      styles: {},
      items: [
        { type: 'beginMarkedContentProps', id: 'p0' },
        { ...glyph, str: 'First line', hasEOL: true },
        { type: 'endMarkedContent', id: 'p0' },
        { ...glyph, str: 'Second line', hasEOL: false },
      ],
    })).toBe('First line\nSecond line')
  })

  it('uses PDF.js match offsets for rectangles before a native highlight appears', async () => {
    render(<iframe title="PDF Viewer" />)
    const firstLine = 'Previous results: '
    const query = 'Results'
    const { iframe, iframeDocument, findController } = installMockPdfViewer({
      pages: [{ pageNumber: 1, textSegments: [firstLine, query] }],
      onFind: vi.fn(),
    })
    // PDF.js selected the capitalized occurrence on the second line.
    findController.pageMatches[0] = [firstLine.length]
    findController.pageMatchesLength[0] = [query.length]
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(0)

    const match = await waitForTextLayerMatch(iframeDocument, 1, query, 0, 0, {
      pdfApp: iframe.contentWindow?.PDFViewerApplication,
    })
    expect(match).toEqual({
      matchedPage: 1,
      rects: [{ left: 32, top: 76, width: 60, height: 20 }],
    })
  })

  it('builds quote and section candidates with deterministic fallbacks', () => {
    const reasons = buildEvidenceSpikeQuoteCandidates(
      '“Quoted” text with enough words to trigger fragment generation because the production chain needs a shorter excerpt for page break fallback behavior,\n' +
        'and it keeps going with several extra words for a later fragment match after the page break simulation. A second sentence makes the sentence fallback distinct.',
    ).map((candidate) => candidate.reason)

    expect(reasons).toEqual(expect.arrayContaining([
      'exact-quote',
      'normalized-quote',
      'window-fragment',
    ]))
    expect(reasons).not.toEqual(expect.arrayContaining([
      'first-sentence-fragment',
      'leading-fragment',
      'trailing-fragment',
    ]))

    expect(
      buildEvidenceSpikeSectionCandidates('Results', 'Quantification').map((candidate) => candidate.query),
    ).toEqual(['Quantification', 'Results'])

    expect(normalizeEvidenceSpikePageHints({ pageNumbers: [4, 4, 0, 9], pageNumber: 2 })).toEqual([4, 9, 2])
  })

  it('prefers a sanitized quote candidate before raw markdown-formatted evidence text', () => {
    const query = 'all proteins changed in the allele lacking the *crb_C* isoform constitute interesting candidates.'
    const candidates = buildEvidenceSpikeQuoteCandidates(query)

    expect(candidates[0]).toEqual({
      query,
      reason: 'exact-quote',
    })
    expect(candidates[1]).toEqual({
      query: 'all proteins changed in the allele lacking the crb_C isoform constitute interesting candidates.',
      reason: 'sanitized-quote',
    })
  })

  it('expands a matched fragment back to the longest contiguous quote available on the page', () => {
    const pageText = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton.',
    ].join(' ')
    const desiredQuote = [
      'In summary, all proteins changed in the allele lacking the *crb_C* isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton and should be prioritized for follow-up experiments.',
    ].join(' ')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(desiredQuote)
      .find((candidate) => candidate.reason === 'window-fragment' && pageText.includes(candidate.query))
      ?.query

    expect(fragmentCandidate).toBeTruthy()
    expect(
      findExpandedEvidenceQueryFromPageText(pageText, desiredQuote, fragmentCandidate ?? ''),
    ).toEqual(expect.objectContaining({
      query: 'all proteins changed in the allele lacking the crb_C isoform constitute interesting candidates in the connection of the Crumbs function in organizing the cytoskeleton',
      startWordIndex: 2,
    }))
  })

  it('uses the dev harness to localize a normalized quote with native PDF.js highlighting', async () => {
    vi.stubEnv('VITE_DEV_MODE', 'true')
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const pages = buildDefaultPages()
    const pageFiveText = joinMockPageRawText(pages[4]!)
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(5, pageFiveText, pageFiveText),
    )

    render(<PdfViewer />)

    showPaperFilesInViewer('doc-1', [singleMainPdfFile({ documentId: 'doc-1', displayName: 'sample.pdf', pageCount: 12 })])
    await waitFor(() => {
      expect(screen.getByText('sample.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => {
        if (query === 'Raw quote with “smart” punctuation') {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 4,
            pageMatches: [0],
            pageMatchesLength: [pageFiveText.length],
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages,
    })

    fireEvent.load(iframe)
    await waitFor(() => {
      expect(window.__pdfViewerEvidenceSpike).toBeTypeOf('function')
    })

    const result = await window.__pdfViewerEvidenceSpike?.({
      quote: 'Raw   quote\nwith “smart” punctuation',
      pageNumber: 4,
      sectionTitle: 'Results',
    } satisfies PdfEvidenceSpikeInput)

    expect(result).toMatchObject({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      matchedQuery: 'Raw quote with “smart” punctuation',
      matchedPage: 5,
      matchesTotal: 1,
      currentMatch: 1,
    })
    expect(fuzzyMatchPdfEvidenceQuote).toHaveBeenCalledWith(expect.objectContaining({
      quote: 'Raw   quote\nwith “smart” punctuation',
      pageHints: [4],
      pages: expect.arrayContaining([
        expect.objectContaining({
          pageNumber: 5,
          text: 'Raw quote with “smart” punctuation',
        }),
      ]),
    }))
    expect(eventBus.findQueries).toEqual(['Raw quote with “smart” punctuation'])
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-kind')).toBe('quote')
    })
  })

  it('keeps the canonical PDF.js page substring when a normalized quote lands natively', async () => {
    vi.stubEnv('VITE_DEV_MODE', 'true')
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const query = 'naive approach among proteins'
    const pageText = 'naïve approach among proteins'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, pageText, pageText, {
        score: 94,
      }),
    )

    render(<PdfViewer />)

    showPaperFilesInViewer('doc-diacritics', [singleMainPdfFile({ documentId: 'doc-diacritics', displayName: 'diacritics.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('diacritics.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (candidateQuery) => ({
        state: candidateQuery === pageText ? 0 : 1,
        total: candidateQuery === pageText ? 1 : 0,
        current: candidateQuery === pageText ? 1 : 0,
        pageIdx: candidateQuery === pageText ? 2 : null,
        pageMatches: candidateQuery === pageText ? [0] : [],
        pageMatchesLength: candidateQuery === pageText ? [pageText.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText] },
        { pageNumber: 4, textSegments: ['Results'] },
      ],
    })

    fireEvent.load(iframe)
    await waitFor(() => {
      expect(window.__pdfViewerEvidenceSpike).toBeTypeOf('function')
    })

    const result = await window.__pdfViewerEvidenceSpike?.({
      quote: query,
      pageNumber: 3,
      sectionTitle: 'Results',
    } satisfies PdfEvidenceSpikeInput)

    expect(result).toMatchObject({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      matchedQuery: pageText,
      matchedPage: 3,
      matchesTotal: 1,
      currentMatch: 1,
    })
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('a page-less quote on a main paper imported as text opens where its text is, with no page from the record', async () => {
    // ALL-1460: evidence from a paper imported from converted text records no page; the
    // PDF tab still finds the quote by its text and highlights it on the page it is on.
    vi.stubEnv('VITE_DEV_MODE', 'true')
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))
    const pageText = 'Wingless was absent from the wing disc.'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, pageText, pageText, { score: 97 }),
    )
    render(<PdfViewer />)
    showPaperFilesInViewer('doc-abc', [singleMainPdfFile({ documentId: 'doc-abc', displayName: 'abc-paper.pdf', pageCount: 4 })])
    await waitFor(() => {
      expect(screen.getByText('abc-paper.pdf')).toBeInTheDocument()
    })
    const { iframe } = installMockPdfViewer({
      onFind: (candidateQuery) => ({
        state: candidateQuery === pageText ? 0 : 1,
        total: candidateQuery === pageText ? 1 : 0,
        current: candidateQuery === pageText ? 1 : 0,
        pageIdx: candidateQuery === pageText ? 2 : null,
        pageMatches: candidateQuery === pageText ? [0] : [],
        pageMatchesLength: candidateQuery === pageText ? [pageText.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Title page'] },
        { pageNumber: 2, textSegments: ['Introduction'] },
        { pageNumber: 3, textSegments: [pageText] },
        { pageNumber: 4, textSegments: ['References'] },
      ],
    })
    fireEvent.load(iframe)
    await waitFor(() => {
      expect(window.__pdfViewerEvidenceSpike).toBeTypeOf('function')
    })

    const result = await window.__pdfViewerEvidenceSpike?.({
      quote: pageText,
      pageNumber: null,
      sectionTitle: 'Results',
    } satisfies PdfEvidenceSpikeInput)

    expect(result).toMatchObject({ status: 'matched', matchedPage: 3, pageHints: [] })
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
  })

  it('acknowledges select navigation and keeps quote highlighting native-only on the matched page', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand()

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-2', [singleMainPdfFile({ documentId: 'doc-2', displayName: 'typed.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('typed.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => {
        if (query === 'Exact quote from PDFX markdown') {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 2,
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual(['Exact quote from PDFX markdown'])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 3,
    }))
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-mode')).toBe('select')
    expect(screen.getByText('Exact quote')).toBeInTheDocument()
  })

  it('accepts chat-dispatched evidence navigation without rendering custom overlay boxes', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-chat', [singleMainPdfFile({ documentId: 'doc-chat', displayName: 'chat-evidence.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('chat-evidence.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === 'Exact quote from PDFX markdown' ? 0 : 1,
        total: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        current: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        pageIdx: query === 'Exact quote from PDFX markdown' ? 2 : null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)
    window.setTimeout(() => {
      const iframeDocument = iframe.contentWindow?.document
      const textLayer = iframeDocument?.querySelector<HTMLElement>(
        '.page[data-page-number="3"] .textLayer',
      )
      if (!iframeDocument || !textLayer) {
        return
      }

      const nativeHighlight = iframeDocument.createElement('span')
      nativeHighlight.className = 'highlight selected'
      nativeHighlight.textContent = 'Exact quote from PDFX markdown'
      nativeHighlight.getBoundingClientRect = () => createMockRect(48, (2 * 900) + 72, 190, 20)
      textLayer.appendChild(nativeHighlight)
      eventBus.dispatch('updatetextlayermatches', { pageIndex: 2 })
    }, 150)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({ anchorId: 'chat-anchor-1' }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual(['Exact quote from PDFX markdown'])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 3,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe).length).toBeGreaterThan(0)
    expect(eventBus.findbarCloseCount).toBe(1)
  })

  it('asks the quote matcher for a table row\'s served cell text, not its Markdown pipes', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))
    render(<PdfViewer />)
    showPaperFilesInViewer('doc-table', [singleMainPdfFile({ documentId: 'doc-table', displayName: 'table-evidence.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('table-evidence.pdf')).toBeInTheDocument()
    })
    const { iframe } = installMockPdfViewer({
      onFind: () => ({ state: 1, total: 0, current: 0, pageIdx: null }),
      pages: buildDefaultPages(),
    })
    fireEvent.load(iframe)

    const row = '| XS1 | 3 | 5 | 4.0 |'
    dispatchPDFViewerNavigateEvidence(buildNavigationCommandFromChatEvidenceRecord({
      entity: 'zeta',
      verified_quote: row,
      page: 3,
      section: 'Results',
      chunk_id: 'chunk-3',
      file_id: MAIN_FILE_ID,
      file_name: 'table-evidence.pdf',
      source_fragments: [{ text: row, span_type: 'table_row', search_text: 'XS1 3 5 4.0' }],
    }))

    await waitFor(() => {
      expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenCalled()
    })
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote).mock.calls.map(([request]) => request.quote)).toEqual(['XS1 3 5 4.0'])
  })

  it('drops an evidence navigation queued while the viewer was cleared for a text paper', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))
    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()

    render(
      <PdfViewer
        activeDocumentOwnerToken={HOME_PDF_VIEWER_OWNER}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    // A hover or click on text-paper evidence while the viewer has no document...
    dispatchPDFViewerNavigateEvidence(buildNavigationCommand({ anchorId: 'text-paper-anchor' }))
    // ...then the viewer is cleared for the text paper, and chat's PDF loads later.
    dispatchPDFViewerDocumentCleared(HOME_PDF_VIEWER_OWNER)
    showPaperFilesInViewer('doc-chat', [singleMainPdfFile({ documentId: 'doc-chat', displayName: 'chat-evidence.pdf', pageCount: 8 })], {
      ownerToken: HOME_PDF_VIEWER_OWNER,
    })
    await waitFor(() => {
      expect(screen.getByText('chat-evidence.pdf')).toBeInTheDocument()
    })
    const { iframe, eventBus } = installMockPdfViewer({
      onFind: () => ({ state: 0, total: 1, current: 1, pageIdx: 2 }),
      pages: buildDefaultPages(),
    })
    fireEvent.load(iframe)

    await new Promise((resolve) => setTimeout(resolve, 500))
    expect(eventBus.findQueries).toEqual([])
    expect(onNavigationComplete).not.toHaveBeenCalled()
    expect(onNavigationStateChange).not.toHaveBeenCalledWith(
      expect.objectContaining({ status: 'matched' }),
    )
  })

  it('matches equivalent chat and curation evidence commands the same way in the shared viewer', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const crbQuote =
      'these, crb 11A22 (null allele) and crb 8F105 (point mutation encoding a truncated protein lacking 23 amino acids), display abnormal PRC morphology in adult eyes, with bulky and closely apposed rhabdomeres'

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-equivalent', [singleMainPdfFile({ documentId: 'doc-equivalent', displayName: 'equivalent.pdf', pageCount: 9 })])
    await waitFor(() => {
      expect(screen.getByText('equivalent.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === crbQuote ? 0 : 1,
        total: query === crbQuote ? 1 : 0,
        current: query === crbQuote ? 1 : 0,
        pageIdx: query === crbQuote ? 6 : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Methods'] },
        { pageNumber: 3, textSegments: ['Background'] },
        { pageNumber: 4, textSegments: ['Controls'] },
        { pageNumber: 5, textSegments: ['Additional results'] },
        { pageNumber: 6, textSegments: ['Discussion'] },
        { pageNumber: 7, textSegments: [crbQuote] },
      ],
    })

    fireEvent.load(iframe)
    window.setTimeout(() => {
      const iframeDocument = iframe.contentWindow?.document
      const textLayer = iframeDocument?.querySelector<HTMLElement>(
        '.page[data-page-number="7"] .textLayer',
      )
      if (!iframeDocument || !textLayer) {
        return
      }

      const nativeHighlight = iframeDocument.createElement('span')
      nativeHighlight.className = 'highlight selected'
      nativeHighlight.textContent = crbQuote
      nativeHighlight.getBoundingClientRect = () => createMockRect(48, (6 * 900) + 72, 520, 20)
      textLayer.appendChild(nativeHighlight)
      eventBus.dispatch('updatetextlayermatches', { pageIndex: 6 })
    }, 150)

    const chatCommand = buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: crbQuote,
      page: 7,
      section: 'Results',
      subsection: 'Photoreceptor Morphology',
      chunk_id: 'chunk-crb-7',
      figure_reference: 'Figure 2',
      file_id: MAIN_FILE_ID,
      file_name: 'equivalent.pdf',
    })
    const curationCommand = buildNavigationCommandFromCurationEvidenceRecord({
      anchor_id: 'anchor-crb-7',
      candidate_id: 'candidate-1',
      source: 'extracted',
      field_keys: ['gene_symbol'],
      field_group_keys: ['identity'],
      is_primary: true,
      file_id: MAIN_FILE_ID,
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        sentence_text: crbQuote,
        snippet_text: crbQuote,
        normalized_text: crbQuote,
        viewer_search_text: `Results: ${crbQuote}`,
        viewer_highlightable: true,
        page_number: 7,
        section_title: 'Results',
        subsection_title: 'Photoreceptor Morphology',
        figure_reference: 'Figure 2',
        chunk_ids: ['chunk-crb-7'],
      },
      created_at: '2026-04-13T00:00:00Z',
      updated_at: '2026-04-13T00:00:00Z',
      warnings: [],
    })

    expect(curationCommand).not.toBeNull()

    dispatchPDFViewerNavigateEvidence(chatCommand)

    await waitFor(() => {
      expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
        status: 'matched',
        degraded: false,
        matchedPage: 7,
        matchedQuery: crbQuote,
      }))
    })

    const chatNavigationState = onNavigationStateChange.mock.calls.at(-1)?.[0]
    onNavigationComplete.mockClear()
    onNavigationStateChange.mockClear()

    dispatchPDFViewerNavigateEvidence(curationCommand!)

    await waitFor(() => {
      expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
        status: 'matched',
        degraded: false,
        matchedPage: 7,
        matchedQuery: crbQuote,
      }))
    })

    const curationNavigationState = onNavigationStateChange.mock.calls.at(-1)?.[0]

    expect(eventBus.findQueries).toEqual([crbQuote, crbQuote])
    expect(chatNavigationState).toEqual(expect.objectContaining({
      status: 'matched',
      degraded: false,
      matchedPage: 7,
      matchedQuery: crbQuote,
    }))
    expect(curationNavigationState).toEqual(expect.objectContaining({
      status: 'matched',
      degraded: false,
      matchedPage: 7,
      matchedQuery: crbQuote,
    }))
    expect(curationNavigationState?.locatorQuality).toBe(
      chatNavigationState?.locatorQuality,
    )
    expect(curationNavigationState?.attemptedQueries).toEqual(
      chatNavigationState?.attemptedQueries,
    )
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe).length).toBeGreaterThan(0)
  })

  it('reports document-global match counts when reusing an existing native PDF.js highlight', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const query = 'Exact quote from PDFX markdown'

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-chat-global-counts', [singleMainPdfFile({ documentId: 'doc-chat-global-counts', displayName: 'chat-global-counts.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('chat-global-counts.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus, findController } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 3 : 0,
        current: candidate === query ? 3 : 0,
        pageIdx: candidate === query ? 2 : null,
        pageMatches: candidate === query ? [0] : [],
        pageMatchesLength: candidate === query ? [query.length] : [],
      }),
      pages: buildDefaultPages(),
    })

    findController.pageMatches[1] = [0, 32]
    findController.pageMatchesLength[1] = [query.length, query.length]

    fireEvent.load(iframe)
    window.setTimeout(() => {
      const iframeDocument = iframe.contentWindow?.document
      const textLayer = iframeDocument?.querySelector<HTMLElement>(
        '.page[data-page-number="3"] .textLayer',
      )
      if (!iframeDocument || !textLayer) {
        return
      }

      const nativeHighlight = iframeDocument.createElement('span')
      nativeHighlight.className = 'highlight selected'
      nativeHighlight.textContent = query
      nativeHighlight.getBoundingClientRect = () => createMockRect(48, (2 * 900) + 72, 190, 20)
      textLayer.appendChild(nativeHighlight)
      eventBus.dispatch('updatetextlayermatches', { pageIndex: 2 })
    }, 150)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({ anchorId: 'chat-global-counts-anchor' }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      matchedPage: 3,
      matchedQuery: query,
      matchesTotal: 3,
      currentMatch: 3,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('tries section context after chat quote localization resolves only to page context', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 88,
      matchedPage: 3,
      matchedQuery: 'Exact quote from PDFX markdown',
      matchedRange: {
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Exact quote from PDFX markdown'.length,
        query: 'Exact quote from PDFX markdown',
      },
      fullQuery: 'Exact quote from PDFX markdown',
      pageRanges: [{
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Exact quote from PDFX markdown'.length,
        query: 'Exact quote from PDFX markdown',
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-chat-page-context', [singleMainPdfFile({ documentId: 'doc-chat-page-context', displayName: 'chat-page-context.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('chat-page-context.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => {
        if (query === 'Results') {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 3,
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: ['Completely different visible text'] },
        { pageNumber: 4, textSegments: ['Results'] },
      ],
    })

    fireEvent.load(iframe)
    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({ anchorId: 'chat-anchor-page-context' }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 3000 })

    expect(eventBus.findQueries).toEqual([
      'Exact quote from PDFX markdown',
      'Quantification',
      'Results',
    ])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'section-fallback',
      locatorQuality: 'section_only',
      degraded: true,
      matchedQuery: 'Results',
      matchedPage: 4,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(screen.getByText('Section fallback')).toBeInTheDocument()
  })

  it('waits for a delayed visible native PDF.js quote match during chat navigation', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const query = 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(6, query, query),
    )

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-chat-native', [singleMainPdfFile({ documentId: 'doc-chat-native', displayName: 'chat-native.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('chat-native.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 1 : 0,
        current: candidate === query ? 1 : 0,
        pageIdx: candidate === query ? 5 : null,
        pageMatches: candidate === query ? [0] : [],
        pageMatchesLength: candidate === query ? [query.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: ['Completely different visible text', 'Results'] },
        { pageNumber: 4, textSegments: ['More text'] },
        { pageNumber: 5, textSegments: ['Discussion'] },
        { pageNumber: 6, textSegments: [], pageContents: query },
      ],
    })

    fireEvent.load(iframe)
    window.setTimeout(() => {
      const iframeDocument = iframe.contentWindow?.document
      const textLayer = iframeDocument?.querySelector<HTMLElement>(
        '.page[data-page-number="6"] .textLayer',
      )
      if (!iframeDocument || !textLayer) {
        return
      }

      const nativeHighlight = iframeDocument.createElement('span')
      nativeHighlight.className = 'highlight selected'
      nativeHighlight.textContent = query
      nativeHighlight.getBoundingClientRect = () => createMockRect(48, (5 * 900) + 72, 190, 20)
      textLayer.appendChild(nativeHighlight)
      eventBus.dispatch('updatetextlayermatches', { pageIndex: 5 })
    }, 350)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'chat-anchor-native',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'exact_quote',
          supports_decision: 'supports',
          snippet_text: query,
          normalized_text: query,
          viewer_search_text: query,
          page_number: 1,
          section_title: 'Results and Discussion',
          subsection_title: query,
          chunk_ids: ['chunk-chat-native'],
        },
        searchText: query,
        pageNumber: 1,
        sectionTitle: 'Results and Discussion',
      }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 1200 })

    expect(eventBus.findQueries.every((entry) => entry === query)).toBe(true)
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 6,
      matchedQuery: query,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    expect(eventBus.findbarCloseCount).toBe(1)
    expect(
      screen.queryByText('Evidence on this page. Quote text was not matched reliably enough to highlight.'),
    ).not.toBeInTheDocument()
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('p.6')
  })

  it('keeps the native fragment highlighted when a longer PDF.js upgrade cannot be verified', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageText = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton.',
    ].join(' ')
    const query = [
      'In summary, all proteins changed in the allele lacking the *crb_C* isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton and should be prioritized for follow-up experiments.',
    ].join(' ')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason === 'window-fragment' && pageText.includes(candidate.query))
      ?.query

    expect(fragmentCandidate).toBeTruthy()
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, pageText, fragmentCandidate ?? '', {
        score: 84,
      }),
    )

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-fragment-preserved', [singleMainPdfFile({ documentId: 'doc-fragment-preserved', displayName: 'fragment-preserved.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('fragment-preserved.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        const isFragment = candidate === fragmentCandidate
        return {
          state: isFragment ? 0 : 1,
          total: isFragment ? 1 : 0,
          current: isFragment ? 1 : 0,
          pageIdx: isFragment ? 2 : null,
          pageMatches: isFragment && fragmentCandidate ? [pageText.indexOf(fragmentCandidate)] : [],
          pageMatchesLength: isFragment && fragmentCandidate ? [fragmentCandidate.length] : [],
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText, 'Results and Discussion'] },
      ],
    })

    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'chat-fragment-preserved-anchor',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'exact_quote',
          supports_decision: 'supports',
          snippet_text: query,
          normalized_text: query,
          viewer_search_text: query,
          page_number: 1,
          section_title: 'Results and Discussion',
          subsection_title: null,
          chunk_ids: ['chunk-chat-fragment-preserved'],
        },
        searchText: query,
        pageNumber: 1,
        sectionTitle: 'Results and Discussion',
      }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 4000 })

    expect(eventBus.findQueries).toContain(fragmentCandidate)
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'normalized_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: fragmentCandidate,
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
  })

  it('does not render quote overlay boxes when quote navigation degrades to page context', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageText = 'naïve approach among proteins'
    const query = 'naive approach among proteins'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, `${pageText}Results`, pageText, {
        score: 94,
      }),
    )

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-native-no-overlay', [singleMainPdfFile({ documentId: 'doc-native-no-overlay', displayName: 'native-no-overlay.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('native-no-overlay.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: () => ({
        state: 1,
        total: 0,
        current: 0,
        pageIdx: null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText, 'Results'] },
      ],
    })

    fireEvent.load(iframe)
    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'chat-native-no-overlay-anchor',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'normalized_quote',
          supports_decision: 'supports',
          snippet_text: query,
          normalized_text: query,
          viewer_search_text: query,
          page_number: 3,
          section_title: 'Results',
          subsection_title: null,
          chunk_ids: ['chunk-chat-native-no-overlay'],
        },
        searchText: query,
        pageNumber: 3,
        sectionTitle: 'Results',
      }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 4000 })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'page-fallback',
      strategy: 'page-hint',
      locatorQuality: 'page_only',
      matchedPage: 3,
    }))
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenCalledWith(expect.objectContaining({
      quote: query,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(0)
  })

  it('dispatches the selected anchor id when a native quote highlight is clicked', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onAnchorSelected = vi.fn()
    const unsubscribe = onPDFViewerEvidenceAnchorSelected(onAnchorSelected)

    render(<PdfViewer pendingNavigation={buildNavigationCommand({ anchorId: 'anchor-click' })} />)

    showPaperFilesInViewer('doc-click', [singleMainPdfFile({ documentId: 'doc-click', displayName: 'clickable.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('clickable.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === 'Exact quote from PDFX markdown' ? 0 : 1,
        total: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        current: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        pageIdx: query === 'Exact quote from PDFX markdown' ? 2 : null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    const nativeHighlight = await waitFor(() => {
      const [highlight] = getNativeSelectedHighlights(iframe)
      expect(highlight).toBeDefined()
      return highlight
    })
    await waitFor(() => {
      expect(nativeHighlight.getAttribute('data-kind')).toBe('quote')
    })

    nativeHighlight.dispatchEvent(new MouseEvent('click', { bubbles: true }))

    expect(onAnchorSelected).toHaveBeenCalledTimes(1)
    expect(onAnchorSelected.mock.calls[0][0].detail).toEqual({
      anchorId: 'anchor-click',
      documentId: 'doc-click',
      ownerToken: null,
    })

    unsubscribe()
  })

  it('keeps one keyboard focus target for a native quote and reattaches it after PDF.js rerenders the match', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onAnchorSelected = vi.fn()
    const unsubscribe = onPDFViewerEvidenceAnchorSelected(onAnchorSelected)
    const query = 'Exact quote from PDFX markdown'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, `${query} Results`, query),
    )

    render(<PdfViewer pendingNavigation={buildNavigationCommand({ anchorId: 'anchor-rerender' })} />)

    showPaperFilesInViewer('doc-rerender', [singleMainPdfFile({ documentId: 'doc-rerender', displayName: 'rerender.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('rerender.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus, rerenderNativeSelection } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 1 : 0,
        current: candidate === query ? 1 : 0,
        pageIdx: candidate === query ? 2 : null,
        pageMatches: candidate === query ? [0] : [],
        pageMatchesLength: candidate === query ? [query.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: ['Exact quote from PDFX ', 'markdown', ' Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(2)
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-kind')).toBe('quote')
    })

    let nativeHighlights = getNativeSelectedHighlights(iframe)
    expect(nativeHighlights.filter((node) => node.getAttribute('tabindex') === '0')).toHaveLength(1)
    expect(nativeHighlights.filter((node) => node.getAttribute('role') === 'button')).toHaveLength(1)
    expect(nativeHighlights[1].hasAttribute('tabindex')).toBe(false)

    nativeHighlights[1].dispatchEvent(new MouseEvent('click', { bubbles: true }))
    expect(onAnchorSelected).toHaveBeenCalledTimes(1)
    expect(onAnchorSelected.mock.calls[0][0].detail.anchorId).toBe('anchor-rerender')

    rerenderNativeSelection(2, 0)
    eventBus.dispatch('updatetextlayermatches', { pageIndex: 2 })

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(2)
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-kind')).toBe('quote')
    })

    nativeHighlights = getNativeSelectedHighlights(iframe)
    expect(nativeHighlights.filter((node) => node.getAttribute('tabindex') === '0')).toHaveLength(1)
    nativeHighlights[1].dispatchEvent(new MouseEvent('click', { bubbles: true }))
    nativeHighlights[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    expect(onAnchorSelected).toHaveBeenCalledTimes(3)

    unsubscribe()
  })

  it('derives highlight rects from the matched substring instead of the whole text span', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const query = 'Exact quote from PDFX markdown'
    const prefix = 'Prefix '
    const suffix = ' suffix'

    render(<PdfViewer pendingNavigation={buildNavigationCommand({ searchText: query })} />)

    showPaperFilesInViewer('doc-2b', [singleMainPdfFile({ documentId: 'doc-2b', displayName: 'substring.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('substring.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 1 : 0,
        current: candidate === query ? 1 : 0,
        pageIdx: candidate === query ? 2 : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: [`${prefix}${query}${suffix}`, 'Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })

    const highlightRect = getNativeSelectedHighlights(iframe)[0].getBoundingClientRect()
    expect(highlightRect.left).toBe(32 + (prefix.length * 5))
    expect(highlightRect.width).toBe(query.length * 5)
  })

  it('uses the selected repeated same-page match index for text-layer highlighting', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const query = 'Exact quote from PDFX markdown'
    const pageText = ['Header', query, 'gap', query, 'Results'].join('')
    const firstMatchIndex = pageText.indexOf(query)
    const secondMatchIndex = pageText.indexOf(query, firstMatchIndex + 1)
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 100,
      matchedPage: 3,
      matchedQuery: query,
      matchedRange: {
        pageNumber: 3,
        rawStart: secondMatchIndex,
        rawEndExclusive: secondMatchIndex + query.length,
        query,
      },
      fullQuery: query,
      pageRanges: [{
        pageNumber: 3,
        rawStart: secondMatchIndex,
        rawEndExclusive: secondMatchIndex + query.length,
        query,
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    render(<PdfViewer pendingNavigation={buildNavigationCommand({ searchText: query })} />)

    showPaperFilesInViewer('doc-2c', [singleMainPdfFile({ documentId: 'doc-2c', displayName: 'repeated.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('repeated.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 2 : 0,
        current: candidate === query ? 2 : 0,
        pageIdx: candidate === query ? 2 : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: ['Header', query, 'gap', query, 'Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })

    expect(getNativeSelectedHighlights(iframe)[0].getBoundingClientRect().top).toBe((2 * 900) + 48 + (3 * 28))
  })

  it('waits for delayed text-layer rendering before degrading a successful quote match', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const query = 'Exact quote from PDFX markdown'
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(3, query, query),
    )

    render(<PdfViewer pendingNavigation={buildNavigationCommand({ searchText: query })} />)

    showPaperFilesInViewer('doc-2d', [singleMainPdfFile({ documentId: 'doc-2d', displayName: 'delayed-text-layer.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('delayed-text-layer.pdf')).toBeInTheDocument()
    })

    const { iframe, appendTextSegment, eventBus } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === query ? 0 : 1,
        total: candidate === query ? 1 : 0,
        current: candidate === query ? 1 : 0,
        pageIdx: candidate === query ? 2 : null,
        pageMatches: candidate === query ? [0] : [],
        pageMatchesLength: candidate === query ? [query.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: [], pageContents: query },
      ],
    })

    fireEvent.load(iframe)

    window.setTimeout(() => {
      appendTextSegment(3, query)
      const iframeDocument = iframe.contentWindow?.document
      const textLayer = iframeDocument?.querySelector<HTMLElement>(
        '.page[data-page-number="3"] .textLayer',
      )
      if (!iframeDocument || !textLayer) {
        return
      }

      const nativeHighlight = iframeDocument.createElement('span')
      nativeHighlight.className = 'highlight selected'
      nativeHighlight.textContent = query
      nativeHighlight.getBoundingClientRect = () => createMockRect(48, (2 * 900) + 72, 190, 20)
      textLayer.appendChild(nativeHighlight)
      eventBus.dispatch('updatetextlayermatches', { pageIndex: 2 })
    }, 150)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })

    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-kind')).toBe('quote')
    })
  })

  it('degrades to page context when a quote resolves to the page but not to a visible native highlight', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const query = 'crumbs ( crb ) mutant eyes'
    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 3,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-native-match'],
      },
      searchText: query,
      pageNumber: 3,
      sectionTitle: 'Results',
    })
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 82,
      matchedPage: 3,
      matchedQuery: query,
      matchedRange: {
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: query.length,
        query,
      },
      fullQuery: query,
      pageRanges: [{
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: query.length,
        query,
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-native-match', [singleMainPdfFile({ documentId: 'doc-native-match', displayName: 'native-match.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('native-match.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: () => ({
        state: 1,
        total: 0,
        current: 0,
        pageIdx: null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: ['Completely different visible text'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual([query, 'Results'])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'page-fallback',
      locatorQuality: 'page_only',
      degraded: true,
      matchedPage: 3,
      matchedQuery: query,
    }))
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(0)
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('matches a contiguous quote fragment before degrading to page context', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const query = [
      'Nevertheless, all proteins changed in the allele lacking',
      'the crb_C isoform constitute interesting candidates in the con-',
      'nection of the Crumbs function in organizing the cytoskeleton.',
    ].join('\n')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason === 'window-fragment')
      ?.query

    expect(fragmentCandidate).toBeTruthy()

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 3,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-window-fragment'],
      },
      searchText: query,
      pageNumber: 3,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-window-fragment', [singleMainPdfFile({ documentId: 'doc-window-fragment', displayName: 'window-fragment.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('window-fragment.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === fragmentCandidate ? 0 : 1,
        total: candidate === fragmentCandidate ? 1 : 0,
        current: candidate === fragmentCandidate ? 1 : 0,
        pageIdx: candidate === fragmentCandidate ? 2 : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: [fragmentCandidate ?? '', 'Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toContain(fragmentCandidate)
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'normalized_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: fragmentCandidate,
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(screen.getByText('Approximate quote')).toBeInTheDocument()
  })

  it('recovers a longer quote span after a fragment match on the resolved page', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageText = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton.',
    ].join(' ')
    const query = [
      'In summary, all proteins changed in the allele lacking the *crb_C* isoform',
      'constitute interesting candidates in the connection of the Crumbs',
      'function in organizing the cytoskeleton and should be prioritized for follow-up experiments.',
    ].join(' ')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason === 'window-fragment' && pageText.includes(candidate.query))
      ?.query
    const expandedQuery = findExpandedEvidenceQueryFromPageText(pageText, query, fragmentCandidate ?? '')?.query

    expect(fragmentCandidate).toBeTruthy()
    expect(expandedQuery).toBe(
      'all proteins changed in the allele lacking the crb_C isoform constitute interesting candidates in the connection of the Crumbs function in organizing the cytoskeleton',
    )

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 1,
        section_title: 'Results and Discussion',
        subsection_title: null,
        chunk_ids: ['chunk-expanded-fragment'],
      },
      searchText: query,
      pageNumber: 1,
      sectionTitle: 'Results and Discussion',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-expanded-fragment', [singleMainPdfFile({ documentId: 'doc-expanded-fragment', displayName: 'expanded-fragment.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('expanded-fragment.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        const inferredRanges = inferMockQueryMatchRanges(pageText, candidate)
        const matched = candidate === fragmentCandidate || inferredRanges.pageMatches.length > 0
        return {
          state: matched ? 0 : 1,
          total: matched ? Math.max(inferredRanges.pageMatches.length, 1) : 0,
          current: matched ? 1 : 0,
          pageIdx: matched ? 2 : null,
          pageMatches: matched ? inferredRanges.pageMatches : [],
          pageMatchesLength: matched ? inferredRanges.pageMatchesLength : [],
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: [pageText, 'Results and Discussion'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual([expandedQuery])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'normalized_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: expect.stringContaining('proteins changed in the allele lacking the crb_C isoform'),
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('keeps a native quote highlight when PDF.js selects a numbered heading span for the matched quote', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const quote = 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
    const numberedHeading = `2.6. ${quote}`

    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createSinglePageFuzzyMatchResult(6, numberedHeading, quote, {
        score: 99,
      }),
    )

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-numbered-heading', [singleMainPdfFile({ documentId: 'doc-numbered-heading', displayName: 'numbered-heading.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('numbered-heading.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        if (candidate === quote) {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 5,
            pageMatches: [0],
            pageMatchesLength: [numberedHeading.length],
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: ['Methods'] },
        { pageNumber: 4, textSegments: ['Results'] },
        { pageNumber: 5, textSegments: ['Discussion'] },
        { pageNumber: 6, textSegments: [numberedHeading] },
      ],
    })

    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'chat-numbered-heading-anchor',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'exact_quote',
          supports_decision: 'supports',
          snippet_text: quote,
          normalized_text: quote,
          viewer_search_text: quote,
          page_number: 1,
          section_title: 'Results and Discussion',
          subsection_title: numberedHeading,
          chunk_ids: ['chunk-numbered-heading'],
        },
        searchText: quote,
        pageNumber: 1,
        sectionTitle: 'Results and Discussion',
      }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual([quote])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 6,
      matchedQuery: quote,
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    expect(screen.queryByText('Section fallback')).not.toBeInTheDocument()
    expect(screen.queryByText('Evidence context highlighted from the nearest section heading. The quote itself was not matched.')).not.toBeInTheDocument()
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('uses the independently matched text-layer span when PDF.js selects the wrong native passage', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const sectionHeading = '2.3. The Molar Abundance of Actins, Opsin, and Crumbs in Fly Eyes'
    const quote = 'Decreased levels of Rh1 induced by mutating the ninaE gene or by removal of Vitamin A precursors from the diet resulted in substantially smaller rhabdomeres'
    const pageText = `${sectionHeading} ${quote} Unrelated intervening text. ${quote}`
    const corpusText = `NFKC-normalized-prefix-with-different-length ${quote} Unrelated intervening text. ${quote}`
    const expectedStart = corpusText.lastIndexOf(quote)

    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      ...createSinglePageFuzzyMatchResult(3, corpusText, quote, {
        score: 98,
      }),
      matchedQuery: quote,
      matchedRange: {
        pageNumber: 3,
        rawStart: expectedStart,
        rawEndExclusive: expectedStart + quote.length,
        query: quote,
      },
      pageRanges: [{
        pageNumber: 3,
        rawStart: expectedStart,
        rawEndExclusive: expectedStart + quote.length,
        query: quote,
      }],
    })

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-wrong-same-page-highlight', [singleMainPdfFile({ documentId: 'doc-wrong-same-page-highlight', displayName: 'wrong-same-page-highlight.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('wrong-same-page-highlight.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        if (candidate === quote) {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 2,
            pageMatches: [0],
            pageMatchesLength: [sectionHeading.length],
          }
        }

        if (candidate === sectionHeading) {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 2,
            pageMatches: [0],
            pageMatchesLength: [sectionHeading.length],
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText], pageContents: corpusText },
      ],
    })

    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'chat-wrong-same-page-highlight-anchor',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'exact_quote',
          supports_decision: 'supports',
          snippet_text: quote,
          normalized_text: quote,
          viewer_search_text: quote,
          page_number: 3,
          section_title: 'Results',
          subsection_title: sectionHeading,
          chunk_ids: ['chunk-wrong-same-page-highlight'],
        },
        searchText: quote,
        pageNumber: 3,
        sectionTitle: 'Results',
      }),
    )

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual([quote])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: quote,
      note: 'Localized the quote with RapidFuzz and highlighted the independently matched PDF text layer span.',
    }))
    expect(screen.queryByText('Evidence context highlighted from the nearest section heading. The quote itself was not matched.')).not.toBeInTheDocument()
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(0)
    await waitFor(() => {
      expect(getEvidenceHighlightRects(iframe).length).toBeGreaterThan(0)
    })
    const overlay = getEvidenceHighlightRects(iframe)[0]
    expect(Number.parseFloat(overlay.style.left)).toBeGreaterThan(300)
  })

  it('recovers the best matching PDF quote span when the stored quote drifts from the page text', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageText = [
      'Actin 5C at 344 +/- 23 fmoles/eye is the most abundant among all actins,',
      'followed by Actin 87E (80 +/- 51 fmoles/eye) and Actin 57B (81 +/- 19 fmoles/eye).',
      'Higher abundance of Actin 5C in comparison to Actin 87E and Actin 57B corroborates',
      'genetic evidence indicating that amongst the six actin genes in the Drosophila genome,',
      'actin 5C is critical for photoreceptor',
    ].join(' ')
    const query = [
      'Actin 5C at 344 ± 23 fmoles/eye is the most abundant among all actins,',
      'followed by Actin 87E (80 ± 51 fmoles/eye) and Actin 57B (81 ± 19 fmoles/eye).',
      'Higher abundance of Actin 5C in comparison to Actin 87E and Actin 57B corroborates',
      'genetic evidence indicating that amongst the six *actin* genes in the *Drosophila* genome,',
      '*actin* 5C is critical for photoreceptor',
    ].join(' ')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason.includes('fragment') && pageText.includes(candidate.query))
      ?.query

    expect(fragmentCandidate).toBeTruthy()

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 1,
        section_title: 'Results',
        subsection_title: '2.3. The Molar Abundance of Actins, Opsin, and Crumbs in Fly Eyes',
        chunk_ids: ['chunk-fuzzy-anchor'],
      },
      searchText: query,
      pageNumber: 1,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-fuzzy-anchor', [singleMainPdfFile({ documentId: 'doc-fuzzy-anchor', displayName: 'fuzzy-anchor.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('fuzzy-anchor.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        const inferredRanges = inferMockQueryMatchRanges(pageText, candidate)
        const matched = candidate === fragmentCandidate || inferredRanges.pageMatches.length > 0
        return {
          state: matched ? 0 : 1,
          total: matched ? Math.max(inferredRanges.pageMatches.length, 1) : 0,
          current: matched ? 1 : 0,
          pageIdx: matched ? 2 : null,
          pageMatches: matched ? inferredRanges.pageMatches : [],
          pageMatchesLength: matched ? inferredRanges.pageMatchesLength : [],
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText, 'Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toHaveLength(1)
    expect(eventBus.findQueries[0]).toContain('Higher abundance of Actin 5C')
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      locatorQuality: 'normalized_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: expect.stringContaining('Higher abundance of Actin 5C'),
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('keeps fuzzy anchoring aligned to the selected repeated match on the same page', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const firstSpan = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs function in organizing the cytoskeleton.',
    ].join(' ')
    const secondSpan = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs function in organizing the cytoskeleton and should be prioritized for the selected occurrence.',
    ].join(' ')
    const pageText = [
      'First occurrence.',
      firstSpan,
      'Bridge text.',
      secondSpan,
      'Results and Discussion',
    ].join(' ')
    const query = [
      'In summary, all proteins changed in the allele lacking the *crb_C* isoform',
      'constitute interesting candidates in the connection of the Crumbs function',
      'in organizing the cytoskeleton and should be prioritized for the selected occurrence.',
    ].join(' ')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason.includes('fragment') && firstSpan.includes(candidate.query) && secondSpan.includes(candidate.query))
      ?.query

    expect(fragmentCandidate).toBeTruthy()

    const firstMatchIndex = pageText.indexOf(fragmentCandidate ?? '')
    const secondMatchIndex = pageText.indexOf(fragmentCandidate ?? '', firstMatchIndex + 1)
    expect(firstMatchIndex).toBeGreaterThanOrEqual(0)
    expect(secondMatchIndex).toBeGreaterThan(firstMatchIndex)
    const secondSpanIndex = pageText.indexOf(secondSpan)
    expect(secondSpanIndex).toBeGreaterThanOrEqual(0)
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 96,
      matchedPage: 3,
      matchedQuery: secondSpan,
      matchedRange: {
        pageNumber: 3,
        rawStart: secondSpanIndex,
        rawEndExclusive: secondSpanIndex + secondSpan.length,
        query: secondSpan,
      },
      fullQuery: secondSpan,
      pageRanges: [{
        pageNumber: 3,
        rawStart: secondSpanIndex,
        rawEndExclusive: secondSpanIndex + secondSpan.length,
        query: secondSpan,
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 1,
        section_title: 'Results and Discussion',
        subsection_title: null,
        chunk_ids: ['chunk-repeated-fuzzy-anchor'],
      },
      searchText: query,
      pageNumber: 1,
      sectionTitle: 'Results and Discussion',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-repeated-fuzzy-anchor', [singleMainPdfFile({ documentId: 'doc-repeated-fuzzy-anchor', displayName: 'repeated-fuzzy-anchor.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('repeated-fuzzy-anchor.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        const inferredRanges = inferMockQueryMatchRanges(pageText, candidate)
        const matched = inferredRanges.pageMatches.length > 0
        return {
          state: matched ? 0 : 1,
          total: matched ? inferredRanges.pageMatches.length : 0,
          current: matched ? Math.min(2, inferredRanges.pageMatches.length) : 0,
          pageIdx: matched ? 2 : null,
          pageMatches: inferredRanges.pageMatches,
          pageMatchesLength: inferredRanges.pageMatchesLength,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageText] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual([secondSpan])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      matchedPage: 3,
      matchedQuery: secondSpan,
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
  })

  it('keeps exact repeated quote recovery aligned to the selected repeated fragment occurrence', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const repeatedQuote = [
      'all proteins changed in the allele lacking the crb_C isoform',
      'constitute interesting candidates in the connection of the Crumbs function in organizing the cytoskeleton.',
    ].join(' ')
    const query = `In summary, ${repeatedQuote}`
    const textSegments = ['Header ', repeatedQuote, ' Bridge ', repeatedQuote, ' Results']
    const pageText = textSegments.join('')
    const fragmentCandidate = buildEvidenceSpikeQuoteCandidates(query)
      .find((candidate) => candidate.reason.includes('fragment') && repeatedQuote.includes(candidate.query))
      ?.query

    expect(fragmentCandidate).toBeTruthy()

    const firstMatchIndex = pageText.indexOf(fragmentCandidate ?? '')
    const secondMatchIndex = pageText.indexOf(fragmentCandidate ?? '', firstMatchIndex + 1)
    expect(firstMatchIndex).toBeGreaterThanOrEqual(0)
    expect(secondMatchIndex).toBeGreaterThan(firstMatchIndex)
    const secondQuoteIndex = pageText.indexOf(repeatedQuote, pageText.indexOf(repeatedQuote) + 1)
    expect(secondQuoteIndex).toBeGreaterThanOrEqual(0)
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 96,
      matchedPage: 3,
      matchedQuery: repeatedQuote,
      matchedRange: {
        pageNumber: 3,
        rawStart: secondQuoteIndex,
        rawEndExclusive: secondQuoteIndex + repeatedQuote.length,
        query: repeatedQuote,
      },
      fullQuery: repeatedQuote,
      pageRanges: [{
        pageNumber: 3,
        rawStart: secondQuoteIndex,
        rawEndExclusive: secondQuoteIndex + repeatedQuote.length,
        query: repeatedQuote,
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 1,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-repeated-exact-anchor'],
      },
      searchText: query,
      pageNumber: 1,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-repeated-exact-anchor', [singleMainPdfFile({ documentId: 'doc-repeated-exact-anchor', displayName: 'repeated-exact-anchor.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('repeated-exact-anchor.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => {
        const inferredRanges = inferMockQueryMatchRanges(pageText, candidate)
        const matched = inferredRanges.pageMatches.length > 0
        return {
          state: matched ? 0 : 1,
          total: matched ? inferredRanges.pageMatches.length : 0,
          current: matched ? Math.min(2, inferredRanges.pageMatches.length) : 0,
          pageIdx: matched ? 2 : null,
          pageMatches: inferredRanges.pageMatches,
          pageMatchesLength: inferredRanges.pageMatchesLength,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toContain(repeatedQuote)
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-single-page',
      matchedPage: 3,
      matchedQuery: repeatedQuote,
      note: 'Localized the quote with RapidFuzz and highlighted the verified native PDF.js span.',
    }))
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)[0].getBoundingClientRect().top).toBe((2 * 900) + 48 + (3 * 28))
  })

  it('falls back to section context when normalized quote selection cannot be reverified natively', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageQuote = 'Actin 87E (80 +/- 51 fmoles/eye) is critical for photoreceptor maintenance.'
    const query = 'Actin 87E (80 ± 51 fmoles/eye) is critical for photoreceptor maintenance.'
    const textSegments = ['Header ', pageQuote, ' Bridge ', pageQuote, ' Results']
    const pageText = textSegments.join('')

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 1,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-pdfjs-offset-anchor'],
      },
      searchText: query,
      pageNumber: 1,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-pdfjs-offset-anchor', [singleMainPdfFile({ documentId: 'doc-pdfjs-offset-anchor', displayName: 'pdfjs-offset-anchor.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('pdfjs-offset-anchor.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (candidate) => {
        const inferredRanges = inferMockQueryMatchRanges(pageText, candidate)
        const matched = candidate === query || candidate === pageQuote || inferredRanges.pageMatches.length > 0
        return {
          state: matched ? 0 : 1,
          total: matched ? Math.max(inferredRanges.pageMatches.length, 1) : 0,
          current: matched ? Math.min(2, Math.max(inferredRanges.pageMatches.length, 1)) : 0,
          pageIdx: matched ? 2 : null,
          pageMatches: inferredRanges.pageMatches,
          pageMatchesLength: inferredRanges.pageMatchesLength,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'section-fallback',
      locatorQuality: 'section_only',
      matchedPage: 3,
      matchedQuery: 'Results',
    }))
    await waitFor(() => {
      expect(getEvidenceHighlightRects(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)[0].getAttribute('data-kind')).toBe('section')
  })

  it('renders hover previews differently from selected evidence highlights', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const hoverCommand = buildNavigationCommand({ mode: 'hover' })
    const selectCommand = buildNavigationCommand({ mode: 'select' })

    const { rerender } = render(<PdfViewer pendingNavigation={hoverCommand} />)

    showPaperFilesInViewer('doc-3', [singleMainPdfFile({ documentId: 'doc-3', displayName: 'hover-select.pdf', pageCount: 8 })])
    await waitFor(() => {
      expect(screen.getByText('hover-select.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === 'Exact quote from PDFX markdown' ? 0 : 1,
        total: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        current: query === 'Exact quote from PDFX markdown' ? 1 : 0,
        pageIdx: query === 'Exact quote from PDFX markdown' ? 2 : null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    })
    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-mode')).toBe('hover')
    })

    rerender(<PdfViewer pendingNavigation={selectCommand} />)

    await waitFor(() => {
      expect(getNativeSelectedHighlights(iframe)[0].getAttribute('data-mode')).toBe('select')
    })
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('highlights a section heading when quote matching fails but section metadata resolves', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'section',
        locator_quality: 'section_only',
        supports_decision: 'supports',
        snippet_text: 'Snippet text exists but should not drive quote search.',
        normalized_text: 'Snippet text exists but should not drive quote search.',
        viewer_search_text: null,
        page_number: 4,
        section_title: 'Results',
        subsection_title: 'Quantification',
        chunk_ids: ['chunk-section'],
      },
      searchText: null,
      pageNumber: 4,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-4', [singleMainPdfFile({ documentId: 'doc-4', displayName: 'section.pdf', pageCount: 12 })])
    await waitFor(() => {
      expect(screen.getByText('section.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === 'Results' ? 0 : 1,
        total: query === 'Results' ? 1 : 0,
        current: query === 'Results' ? 1 : 0,
        pageIdx: query === 'Results' ? 3 : null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(eventBus.findQueries).toEqual(['Quantification', 'Results'])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'section-fallback',
      locatorQuality: 'section_only',
      degraded: true,
      matchedQuery: 'Results',
      matchedPage: 4,
    }))
    await waitFor(() => {
      expect(getEvidenceHighlightRects(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)[0].getAttribute('data-kind')).toBe('section')
    expect(screen.getByText('Section fallback')).toBeInTheDocument()
  })

  it('uses hinted pages for RapidFuzz localization and degrades to a page banner without quote retry loops', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: 'Repeated   quote\nwith “smart” punctuation and enough extra words to keep the retry chain moving before page fallback.',
        normalized_text: 'Repeated quote with "smart" punctuation and enough extra words to keep the retry chain moving before page fallback.',
        viewer_search_text: 'Repeated   quote\nwith “smart” punctuation and enough extra words to keep the retry chain moving before page fallback.',
        page_number: 3,
        section_title: null,
        subsection_title: null,
        chunk_ids: ['chunk-page-fallback'],
      },
      searchText: 'Repeated   quote\nwith “smart” punctuation and enough extra words to keep the retry chain moving before page fallback.',
      pageNumber: 3,
      sectionTitle: null,
    })
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 78,
      matchedPage: 3,
      matchedQuery: 'Repeated quote with "smart" punctuation',
      matchedRange: {
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Repeated quote with "smart" punctuation'.length,
        query: 'Repeated quote with "smart" punctuation',
      },
      fullQuery: 'Repeated quote with "smart" punctuation',
      pageRanges: [{
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Repeated quote with "smart" punctuation'.length,
        query: 'Repeated quote with "smart" punctuation',
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-5', [singleMainPdfFile({ documentId: 'doc-5', displayName: 'page-fallback.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('page-fallback.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: () => ({
        state: 1,
        total: 0,
        current: 0,
        pageIdx: null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(fuzzyMatchPdfEvidenceQuote).toHaveBeenCalledWith(expect.objectContaining({
      pageHints: [3],
    }))
    expect(eventBus.findDispatches).toEqual([{
      query: 'Repeated quote with "smart" punctuation',
      pageBeforeDispatch: 3,
    }])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'page-fallback',
      locatorQuality: 'page_only',
      degraded: true,
      matchedPage: 3,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Evidence on this page. Quote text was not matched reliably enough to highlight.',
    )
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Page fallback · p.3')
  })

  it('degrades to page fallback when PDF.js finds a quote but no reliable text-layer rects can be derived', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: 'Raw quote with “smart” punctuation',
        normalized_text: 'Raw quote with "smart" punctuation',
        viewer_search_text: 'Raw quote with “smart” punctuation',
        page_number: 3,
        section_title: null,
        subsection_title: null,
        chunk_ids: ['chunk-strict-gate'],
      },
      searchText: 'Raw quote with “smart” punctuation',
      pageNumber: 3,
      sectionTitle: null,
    })
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce({
      found: true,
      strategy: 'rapidfuzz-single-page',
      score: 90,
      matchedPage: 3,
      matchedQuery: 'Raw quote with “smart” punctuation',
      matchedRange: {
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Raw quote with “smart” punctuation'.length,
        query: 'Raw quote with “smart” punctuation',
      },
      fullQuery: 'Raw quote with “smart” punctuation',
      pageRanges: [{
        pageNumber: 3,
        rawStart: 0,
        rawEndExclusive: 'Raw quote with “smart” punctuation'.length,
        query: 'Raw quote with “smart” punctuation',
      }],
      crossPage: false,
      note: 'Localized quote text against PDF.js page text using RapidFuzz.',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-5b', [singleMainPdfFile({ documentId: 'doc-5b', displayName: 'strict-gate.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('strict-gate.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => ({
        state: query.includes('quote') ? 0 : 1,
        total: query.includes('quote') ? 1 : 0,
        current: query.includes('quote') ? 1 : 0,
        pageIdx: query.includes('quote') ? 2 : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Already normalized quote text'] },
        { pageNumber: 3, textSegments: ['Completely different visible text', 'Results'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 4000 })

    expect(onNavigationStateChange).toHaveBeenCalledWith(expect.objectContaining({
      status: 'page-fallback',
      locatorQuality: 'page_only',
      degraded: true,
      matchedPage: 3,
    }))

    expect(eventBus.findQueries).toEqual(['Raw quote with “smart” punctuation'])
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Evidence on this page. Quote text was not matched reliably enough to highlight.',
    )
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Page fallback · p.3')
  })

  it('does not treat a zero-count PDF.js FOUND state as a real quote match', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const ghostQuote = 'Ghost quote that PDF.js should not pretend to find'
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: ghostQuote,
        normalized_text: ghostQuote,
        viewer_search_text: ghostQuote,
        page_number: null,
        section_title: null,
        subsection_title: null,
        chunk_ids: ['chunk-zero-count-found'],
      },
      searchText: ghostQuote,
      pageNumber: null,
      sectionTitle: null,
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-zero-count-found', [singleMainPdfFile({ documentId: 'doc-zero-count-found', displayName: 'zero-count-found.pdf', pageCount: 6 })])
    await waitFor(() => {
      expect(screen.getByText('zero-count-found.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: () => ({
        state: 0,
        total: 0,
        current: 0,
        pageIdx: null,
        viewerPageNumber: 1,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'not-found',
      locatorQuality: 'unresolved',
      degraded: true,
      matchedPage: null,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
  })

  it('degrades to the native anchor-page highlight for a cross-page quote without rendering quote overlays', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const pageThreeText = 'Cross-page quote start appears near the bottom of the anchor page and continues'
    const pageFourText = 'onto the next page where the remaining evidence text finishes cleanly.'
    const query = `${pageThreeText} ${pageFourText}`
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockResolvedValueOnce(
      createCrossPageFuzzyMatchResult(3, pageThreeText, 4, pageFourText, query),
    )

    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'normalized_quote',
        supports_decision: 'supports',
        snippet_text: query,
        normalized_text: query,
        viewer_search_text: query,
        page_number: 3,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-cross-page-quote'],
      },
      searchText: query,
      pageNumber: 3,
      sectionTitle: 'Results',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-cross-page-quote', [singleMainPdfFile({ documentId: 'doc-cross-page-quote', displayName: 'cross-page-quote.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('cross-page-quote.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (candidate) => ({
        state: candidate === pageThreeText ? 0 : 1,
        total: candidate === pageThreeText ? 1 : 0,
        current: candidate === pageThreeText ? 1 : 0,
        pageIdx: candidate === pageThreeText ? 2 : null,
        pageMatches: candidate === pageThreeText ? [0] : [],
        pageMatchesLength: candidate === pageThreeText ? [pageThreeText.length] : [],
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [pageThreeText] },
        { pageNumber: 4, textSegments: [pageFourText] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 4000 })

    expect(eventBus.findQueries).toEqual([pageThreeText])
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      strategy: 'rapidfuzz-stitched-page',
      locatorQuality: 'normalized_quote',
      degraded: true,
      matchedPage: 3,
      matchedQuery: pageThreeText,
      note: 'Localized the quote with RapidFuzz and kept the best native anchor-page PDF.js highlight because the recovered span crosses pages.',
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe)).toHaveLength(1)
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('p.3')
  })

  it('falls back to subsection highlighting before a plain page banner when quote rects are unavailable', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.',
        normalized_text: 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.',
        viewer_search_text: 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.',
        page_number: 1,
        section_title: 'Results and Discussion',
        subsection_title: 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants',
        chunk_ids: ['chunk-live-repro'],
      },
      searchText: 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.',
      pageNumber: 1,
      sectionTitle: 'Results and Discussion',
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-live-repro', [singleMainPdfFile({ documentId: 'doc-live-repro', displayName: 'live-repro.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('live-repro.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.'
          || query === 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
          ? 1
          : 1,
        total: query === 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.'
          || query === 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
          ? 1
          : 0,
        current: query === 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.'
          || query === 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
          ? 1
          : 0,
        pageIdx: null,
        viewerPageNumber: query === 'Actin 87E accumulated to a higher molar abundance in mutant fly eyes.'
          || query === 'Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'
          ? 6
          : null,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: ['Methods'] },
        { pageNumber: 4, textSegments: ['Figure legends'] },
        { pageNumber: 5, textSegments: ['Discussion'] },
        { pageNumber: 6, textSegments: ['2.6. Changes in Molecular Organization Following Abnormal PRC Development in crumbs Mutants'] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    }, { timeout: 3000 })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'section-fallback',
      locatorQuality: 'section_only',
      degraded: true,
      matchedPage: 6,
    }))
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Section fallback · p.6')
    await waitFor(() => {
      expect(getEvidenceHighlightRects(iframe)).toHaveLength(1)
    })
    expect(getEvidenceHighlightRects(iframe)[0].getAttribute('data-kind')).toBe('section')
  })

  it('ignores stale async quote results when a newer evidence click wins', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const slowQuery = 'Slow quote from page six'
    const fastQuery = 'Fast quote from page three'

    render(
      <PdfViewer
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-stale-async', [singleMainPdfFile({ documentId: 'doc-stale-async', displayName: 'stale-async.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('stale-async.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => ({
        state: query === slowQuery || query === fastQuery ? 0 : 1,
        total: query === slowQuery || query === fastQuery ? 1 : 0,
        current: query === slowQuery || query === fastQuery ? 1 : 0,
        pageIdx: query === fastQuery ? 2 : 5,
        delayedSelection: query === slowQuery
          ? {
              pageIdx: 5,
              viewerPageNumber: 6,
              delayMs: 350,
            }
          : undefined,
      }),
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [fastQuery] },
        { pageNumber: 4, textSegments: ['Figure legends'] },
        { pageNumber: 5, textSegments: ['Discussion'] },
        { pageNumber: 6, textSegments: [slowQuery] },
      ],
    })

    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(
      buildNavigationCommand({
        anchorId: 'slow-anchor',
        anchor: {
          anchor_kind: 'snippet',
          locator_quality: 'exact_quote',
          supports_decision: 'supports',
          snippet_text: slowQuery,
          normalized_text: slowQuery,
          viewer_search_text: slowQuery,
          page_number: 6,
          section_title: 'Discussion',
          subsection_title: null,
          chunk_ids: ['chunk-slow'],
        },
        searchText: slowQuery,
        pageNumber: 6,
        sectionTitle: 'Discussion',
      }),
    )
    window.setTimeout(() => {
      dispatchPDFViewerNavigateEvidence(
        buildNavigationCommand({
          anchorId: 'fast-anchor',
          anchor: {
            anchor_kind: 'snippet',
            locator_quality: 'exact_quote',
            supports_decision: 'supports',
            snippet_text: fastQuery,
            normalized_text: fastQuery,
            viewer_search_text: fastQuery,
            page_number: 3,
            section_title: 'Results',
            subsection_title: null,
            chunk_ids: ['chunk-fast'],
          },
          searchText: fastQuery,
          pageNumber: 3,
          sectionTitle: 'Results',
        }),
      )
    }, 50)

    await waitFor(() => {
      expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
        status: 'matched',
        locatorQuality: 'exact_quote',
        degraded: false,
        matchedPage: 3,
        matchedQuery: fastQuery,
      }))
    }, { timeout: 4000 })

    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe).some((node) => node.textContent?.includes(fastQuery))).toBe(true)
    expect(eventBus.findQueries).toEqual([fastQuery])
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('p.3')
  })

  it('ignores stale async section fallback results when a newer evidence click wins', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const slowSection = 'Discussion'
    const fastQuery = 'Fast quote from page three'
    const slowCommand = buildNavigationCommand({
      anchorId: 'slow-section-anchor',
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'section_only',
        supports_decision: 'supports',
        snippet_text: null,
        sentence_text: null,
        normalized_text: null,
        viewer_search_text: null,
        page_number: 6,
        section_title: slowSection,
        subsection_title: null,
        chunk_ids: ['chunk-slow-section'],
      },
      searchText: null,
      pageNumber: 6,
      sectionTitle: slowSection,
    })
    const fastCommand = buildNavigationCommand({
      anchorId: 'fast-quote-anchor',
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: fastQuery,
        normalized_text: fastQuery,
        viewer_search_text: fastQuery,
        page_number: 3,
        section_title: 'Results',
        subsection_title: null,
        chunk_ids: ['chunk-fast-quote'],
      },
      searchText: fastQuery,
      pageNumber: 3,
      sectionTitle: 'Results',
    })

    const { rerender } = render(
      <PdfViewer
        pendingNavigation={slowCommand}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-stale-section', [singleMainPdfFile({ documentId: 'doc-stale-section', displayName: 'stale-section.pdf', pageCount: 10 })])
    await waitFor(() => {
      expect(screen.getByText('stale-section.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => {
        if (query === slowSection) {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 5,
            dispatchDelayMs: 350,
          }
        }

        if (query === fastQuery) {
          return {
            state: 0,
            total: 1,
            current: 1,
            pageIdx: 2,
          }
        }

        return {
          state: 1,
          total: 0,
          current: 0,
          pageIdx: null,
        }
      },
      pages: [
        { pageNumber: 1, textSegments: ['Introduction'] },
        { pageNumber: 2, textSegments: ['Background'] },
        { pageNumber: 3, textSegments: [fastQuery] },
        { pageNumber: 4, textSegments: ['Figure legends'] },
        { pageNumber: 5, textSegments: ['Methods'] },
        { pageNumber: 6, textSegments: [slowSection] },
      ],
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(eventBus.findQueries).toEqual([slowSection])
    })

    rerender(
      <PdfViewer
        pendingNavigation={fastCommand}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    await waitFor(() => {
      expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
        status: 'matched',
        locatorQuality: 'exact_quote',
        degraded: false,
        matchedPage: 3,
        matchedQuery: fastQuery,
      }))
    }, { timeout: 4000 })

    await new Promise<void>((resolve) => {
      window.setTimeout(() => resolve(), 500)
    })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'matched',
      locatorQuality: 'exact_quote',
      degraded: false,
      matchedPage: 3,
      matchedQuery: fastQuery,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    expect(getNativeSelectedHighlights(iframe).some((node) => node.textContent?.includes(fastQuery))).toBe(true)
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('p.3')
    expect(eventBus.findQueries[0]).toBe(slowSection)
    expect(eventBus.findQueries.at(-1)).toBe(fastQuery)
    expect(eventBus.findQueries.filter((query) => query === fastQuery).length).toBeGreaterThanOrEqual(1)
  })

  it('shows an unresolved marker when no reliable quote, section, or page target exists', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const onNavigationComplete = vi.fn()
    const onNavigationStateChange = vi.fn()
    const command = buildNavigationCommand({
      anchor: {
        anchor_kind: 'document',
        locator_quality: 'unresolved',
        supports_decision: 'supports',
        snippet_text: null,
        sentence_text: null,
        normalized_text: null,
        viewer_search_text: null,
        page_number: null,
        section_title: null,
        subsection_title: null,
        chunk_ids: ['chunk-unresolved'],
      },
      searchText: null,
      pageNumber: null,
      sectionTitle: null,
    })

    render(
      <PdfViewer
        pendingNavigation={command}
        onNavigationComplete={onNavigationComplete}
        onNavigationStateChange={onNavigationStateChange}
      />,
    )

    showPaperFilesInViewer('doc-6', [singleMainPdfFile({ documentId: 'doc-6', displayName: 'unresolved.pdf', pageCount: 6 })])
    await waitFor(() => {
      expect(screen.getByText('unresolved.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: () => ({
        state: 1,
        total: 0,
        current: 0,
        pageIdx: null,
      }),
      pages: buildDefaultPages(),
    })

    fireEvent.load(iframe)

    await waitFor(() => {
      expect(onNavigationComplete).toHaveBeenCalledTimes(1)
    })

    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      status: 'not-found',
      locatorQuality: 'unresolved',
      degraded: true,
      matchedPage: null,
    }))
    expect(getEvidenceHighlightRects(iframe)).toHaveLength(0)
    // Evidence with no page: the file is open, and the banner says the quote was not located in it.
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Opened unresolved.pdf, but this quote could not be located in it.',
    )
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent(/^Unresolved$/)
  })

  it('localizes composite multi-fragment prose evidence spanning disjoint pages (Page 1 and Page 6) from both chat and review projections and cycles across passages', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const page1Frag1 = 'MS Western workflow is employed to determine molar abundances of proteins in eyes of Drosophila melanogaster.'
    const page1Frag2 = 'Here, the molar abundance of proteins of the PT machinery is determined in crumbs (crb) mutant eyes.'
    const page6Frag3 = 'Molar abundance of Crb corroborated our expectations for the different genetic lesions: crb 11A22 is a protein null allele.'
    const page6Frag4 = 'In line with this, we detected 0.4 fmoles Crb protein/eye in crb 8F105 compared to 1.0 fmoles/eye in control flies.'
    const page6Frag5 = 'This is significantly less than in controls and reflects the difference in severity of the mutant phenotype.'

    const crbFragments = [
      {
        span_id: 'chunk-p1:s0002',
        chunk_id: 'chunk-p1',
        file_id: MAIN_FILE_ID,
        file_name: 'sample_fly_publication.pdf',
        page: 1,
        section: 'Abstract',
        subsection: null,
        span_type: 'sentence',
        text: page1Frag1,
      },
      {
        span_id: 'chunk-p1:s0004',
        chunk_id: 'chunk-p1',
        file_id: MAIN_FILE_ID,
        file_name: 'sample_fly_publication.pdf',
        page: 1,
        section: 'Abstract',
        subsection: null,
        span_type: 'sentence',
        text: page1Frag2,
      },
      {
        span_id: 'chunk-p6:s0000',
        chunk_id: 'chunk-p6',
        file_id: MAIN_FILE_ID,
        file_name: 'sample_fly_publication.pdf',
        page: 6,
        section: '2. Results and Discussion',
        subsection: '2.5. Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins',
        span_type: 'sentence',
        text: page6Frag3,
      },
      {
        span_id: 'chunk-p6:s0002',
        chunk_id: 'chunk-p6',
        file_id: MAIN_FILE_ID,
        file_name: 'sample_fly_publication.pdf',
        page: 6,
        section: '2. Results and Discussion',
        subsection: '2.5. Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins',
        span_type: 'sentence',
        text: page6Frag4,
      },
      {
        span_id: 'chunk-p6:s0003',
        chunk_id: 'chunk-p6',
        file_id: MAIN_FILE_ID,
        file_name: 'sample_fly_publication.pdf',
        page: 6,
        section: '2. Results and Discussion',
        subsection: '2.5. Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins',
        span_type: 'sentence',
        text: page6Frag5,
      },
    ]
    const compositeQuote = crbFragments.map((fragment) => fragment.text).join('\n\n')

    const pages: MockPageSpec[] = [
      {
        pageNumber: 1,
        textSegments: [
          'Abstract',
          page1Frag1,
          'An intervening sentence not cited as evidence.',
          page1Frag2,
        ],
      },
      { pageNumber: 2, textSegments: ['Introduction text on page 2.'] },
      { pageNumber: 3, textSegments: ['Methods text on page 3.'] },
      { pageNumber: 4, textSegments: ['Results text on page 4.'] },
      { pageNumber: 5, textSegments: ['Results text on page 5.'] },
      {
        pageNumber: 6,
        textSegments: [
          '2. Results and Discussion',
          '2.5. Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins',
          page6Frag3,
          'Unrelated intervening sentence on page 6.',
          page6Frag4,
          page6Frag5,
        ],
      },
    ]

    const onNavigationStateChange = vi.fn()
    render(<PdfViewer onNavigationStateChange={onNavigationStateChange} />)

    showPaperFilesInViewer('doc-crb', [
      singleMainPdfFile({ documentId: 'doc-crb', displayName: 'sample_fly_publication.pdf', pageCount: 6 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('sample_fly_publication.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    // 1) Chat evidence record with 5 source_fragments across Page 1 and Page 6.
    const chatCommand = buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crumbs (crb)',
      verified_quote: compositeQuote,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      file_name: 'sample_fly_publication.pdf',
      source_fragments: crbFragments,
    })

    dispatchPDFViewerNavigateEvidence(chatCommand)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 5')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.1')
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenCalledTimes(1)
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenLastCalledWith(expect.objectContaining({
      quote: page1Frag1,
      pageHints: [1],
      minScore: 70,
    }))

    // Cycle to passage 2 (still Page 1) then passage 3 (jumps to Page 6).
    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))
    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('2 / 5')
    })
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenLastCalledWith(expect.objectContaining({
      quote: page1Frag2,
      pageHints: [1],
    }))

    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))
    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('3 / 5')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.6')
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenLastCalledWith(expect.objectContaining({
      quote: page6Frag3,
      pageHints: [6],
    }))
    expect(getNativeSelectedHighlights(iframe).some((node) => node.textContent?.includes(page6Frag3))).toBe(true)

    // 2) Review & Curate envelope evidence projection with the same 5 fragments.
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockClear()
    const projectionCommand = buildNavigationCommandFromEnvelopeEvidenceProjection({
      anchor_id: 'projection-crb-1',
      evidence_record_id: 'evidence-9495d9228577dcb0',
      envelope_id: 'envelope-1',
      object_id: 'object-crb',
      object_type: 'Gene',
      field_path: 'mention',
      envelope_revision: 1,
      document_id: 'doc-crb',
      file_id: MAIN_FILE_ID,
      quote: compositeQuote,
      page_number: 1,
      page_label: '1',
      chunk_id: 'chunk-p1',
      chunk_ids: ['chunk-p1', 'chunk-p6'],
      section_title: 'Abstract',
      subsection_title: null,
      anchor: {
        anchor_kind: 'snippet',
        locator_quality: 'exact_quote',
        supports_decision: 'supports',
        snippet_text: compositeQuote,
        sentence_text: compositeQuote,
        page_number: 1,
        section_title: 'Abstract',
        subsection_title: null,
        chunk_ids: ['chunk-p1', 'chunk-p6'],
      },
      metadata: {
        source_record: {
          file_id: MAIN_FILE_ID,
          file_name: 'sample_fly_publication.pdf',
          verified_quote: compositeQuote,
          source_fragments: crbFragments,
        },
      },
    })!

    dispatchPDFViewerNavigateEvidence(projectionCommand)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 5')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.1')

    // Previous from 1 / 5 wraps cleanly to 5 / 5 on Page 6.
    fireEvent.click(screen.getByRole('button', { name: 'Previous evidence passage' }))
    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('5 / 5')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.6')
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenLastCalledWith(expect.objectContaining({
      quote: page6Frag5,
      pageHints: [6],
    }))

    // Subsequent single-fragment evidence clears passage cycling controls cleanly.
    dispatchPDFViewerNavigateEvidence(buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: page1Frag1,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [crbFragments[0]!],
    }))

    await waitFor(() => {
      expect(screen.queryByTestId('pdf-evidence-passage-controls')).not.toBeInTheDocument()
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.1')
  })

  it('falls forward to a matching passage on initial multi-fragment click when passage 1 does not match, while explicit passage selection stays honest', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const missingFrag = 'Corrupted OCR passage that will not match the PDF text.'
    const matchedFrag = 'Molar abundance of Crb corroborated our expectations on page six.'

    const pages: MockPageSpec[] = [
      { pageNumber: 1, textSegments: ['Abstract', 'Unrelated abstract text.'] },
      { pageNumber: 2, textSegments: ['2. Results and Discussion', matchedFrag] },
    ]

    render(<PdfViewer />)
    showPaperFilesInViewer('doc-crb-fallback', [
      singleMainPdfFile({ documentId: 'doc-crb-fallback', displayName: 'fallback.pdf', pageCount: 2 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('fallback.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    const command = buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: `${missingFrag}\n\n${matchedFrag}`,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [
        { span_id: 's1', chunk_id: 'c1', file_id: MAIN_FILE_ID, page: 1, section: 'Abstract', text: missingFrag },
        { span_id: 's2', chunk_id: 'c2', file_id: MAIN_FILE_ID, page: 2, section: '2. Results and Discussion', text: matchedFrag },
      ],
    })

    // Initial click scans past unmatchable passage 1 and lands cleanly on passage 2.
    dispatchPDFViewerNavigateEvidence(command)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('2 / 2')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.2')

    // Explicitly stepping back to passage 1 degrades honestly to passage 1's section fallback on page 1.
    fireEvent.click(screen.getByRole('button', { name: 'Previous evidence passage' }))

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 2')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Section fallback · p.1')
  })

  it('degrades passage 2 without a section honestly to page fallback instead of inheriting passage 1 section', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const page1Frag = 'Abstract sentence matched on page one.'
    const page2MissingFrag = 'Missing sentence on page two with no section.'

    const pages: MockPageSpec[] = [
      { pageNumber: 1, textSegments: ['Abstract', page1Frag] },
      { pageNumber: 2, textSegments: ['Unrelated page two prose without heading match.'] },
    ]

    render(<PdfViewer />)
    showPaperFilesInViewer('doc-missing-section', [
      singleMainPdfFile({ documentId: 'doc-missing-section', displayName: 'sectionless.pdf', pageCount: 2 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('sectionless.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: `${page1Frag}\n\n${page2MissingFrag}`,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [
        { span_id: 's1', chunk_id: 'c1', file_id: MAIN_FILE_ID, page: 1, section: 'Abstract', text: page1Frag },
        { span_id: 's2', chunk_id: 'c2', file_id: MAIN_FILE_ID, page: 2, section: null, text: page2MissingFrag },
      ],
    }))

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 2')
    })

    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('2 / 2')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Page fallback · p.2')
    expect(screen.getByTestId('pdf-evidence-status-pill')).not.toHaveTextContent('Section fallback')
  })

  it('does not silently fall forward to passage 2 when the RapidFuzz matcher throws on passage 1', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const frag1 = 'First passage whose matcher call fails with 500.'
    const frag2 = 'Second passage that would match on page two.'
    const pages: MockPageSpec[] = [
      { pageNumber: 1, textSegments: ['Abstract', frag1] },
      { pageNumber: 2, textSegments: ['Results', frag2] },
    ]

    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockRejectedValueOnce(new Error('500 matcher outage'))

    render(<PdfViewer />)
    showPaperFilesInViewer('doc-matcher-error', [
      singleMainPdfFile({ documentId: 'doc-matcher-error', displayName: 'error.pdf', pageCount: 2 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('error.pdf')).toBeInTheDocument()
    })

    const { iframe } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    dispatchPDFViewerNavigateEvidence(buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: `${frag1}\n\n${frag2}`,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [
        { span_id: 's1', chunk_id: 'c1', file_id: MAIN_FILE_ID, page: 1, section: 'Abstract', text: frag1 },
        { span_id: 's2', chunk_id: 'c2', file_id: MAIN_FILE_ID, page: 2, section: 'Results', text: frag2 },
      ],
    }))

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent(/^Unresolved$/)
    })
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Could not verify this quote in the PDF because the quote matcher request failed.',
    )
    expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 2')
    expect(vi.mocked(fuzzyMatchPdfEvidenceQuote)).toHaveBeenCalledTimes(1)
  })

  it('handles rapid double-click Next, overlapping passage jump + Previous, hover-originated stepping, and external cancellation cleanly', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const frag1 = 'First passage on page one.'
    const frag2 = 'Second passage on page two.'
    const frag3 = 'Third passage on page three.'
    const pages: MockPageSpec[] = [
      { pageNumber: 1, textSegments: ['Abstract', frag1] },
      { pageNumber: 2, textSegments: ['Methods', frag2] },
      { pageNumber: 3, textSegments: ['Results', frag3] },
    ]

    const onNavigationStateChange = vi.fn()
    render(<PdfViewer onNavigationStateChange={onNavigationStateChange} />)
    showPaperFilesInViewer('doc-rapid', [
      singleMainPdfFile({ documentId: 'doc-rapid', displayName: 'rapid.pdf', pageCount: 3 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('rapid.pdf')).toBeInTheDocument()
    })

    const { iframe, eventBus } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    const hoverMultiCommand = buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: `${frag1}\n\n${frag2}\n\n${frag3}`,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [
        { span_id: 's1', chunk_id: 'c1', file_id: MAIN_FILE_ID, page: 1, section: 'Abstract', text: frag1 },
        { span_id: 's2', chunk_id: 'c2', file_id: MAIN_FILE_ID, page: 2, section: 'Methods', text: frag2 },
        { span_id: 's3', chunk_id: 'c3', file_id: MAIN_FILE_ID, page: 3, section: 'Results', text: frag3 },
      ],
    }, 'hover')

    dispatchPDFViewerNavigateEvidence(hoverMultiCommand)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 3')
    })

    // Rapid double-click Next (0 -> 1 -> 2) while stepping from a hover-originated session forces mode: 'select'.
    let resolveSlowPassage2!: (value: PdfEvidenceFuzzyMatchResult) => void
    const slowPassage2Promise = new Promise<PdfEvidenceFuzzyMatchResult>((resolve) => {
      resolveSlowPassage2 = resolve
    })
    let slowPassage2Pending = true
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => {
      if (slowPassage2Pending && request.quote === frag2) {
        slowPassage2Pending = false
        return slowPassage2Promise
      }
      return buildMockFuzzyMatchResponse(request)
    })

    const nextButton = screen.getByRole('button', { name: 'Next evidence passage' })
    fireEvent.click(nextButton)
    fireEvent.click(nextButton)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('3 / 3')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.3')
    expect(onNavigationStateChange).toHaveBeenLastCalledWith(expect.objectContaining({
      mode: 'select',
      matchedPage: 3,
      passageIndex: 3,
      passageCount: 3,
    }))

    // Resolving the superseded passage 2 promise must NOT overwrite passage 3.
    resolveSlowPassage2(createSinglePageFuzzyMatchResult(2, pages[1]!.textSegments.join(' '), frag2))
    await new Promise((resolve) => setTimeout(resolve, 25))
    expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('3 / 3')

    // Overlapping direct event jump to passage 2 followed immediately by Previous steps cleanly to passage 1 (0) without replaying passage 2.
    let resolveEventPassage2!: (value: PdfEvidenceFuzzyMatchResult) => void
    const eventPassage2Promise = new Promise<PdfEvidenceFuzzyMatchResult>((resolve) => {
      resolveEventPassage2 = resolve
    })
    let eventPassage2Pending = true
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => {
      if (eventPassage2Pending && request.quote === frag2) {
        eventPassage2Pending = false
        return eventPassage2Promise
      }
      return buildMockFuzzyMatchResponse(request)
    })

    dispatchPDFViewerNavigateEvidence({
      ...hoverMultiCommand,
      mode: 'select',
      activeFragmentIndex: 1,
    })
    fireEvent.click(screen.getByRole('button', { name: 'Previous evidence passage' }))

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 3')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.1')

    resolveEventPassage2(createSinglePageFuzzyMatchResult(2, pages[1]!.textSegments.join(' '), frag2))
    await new Promise((resolve) => setTimeout(resolve, 25))
    expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 3')

    // External cancellation via Find in PDF while a passage request is in flight must clear navigationInFlightRef
    // so subsequent navigation and native highlight reconciliation continue working normally.
    let resolveCancelledStep!: (value: PdfEvidenceFuzzyMatchResult) => void
    let cancelledStepPending = true
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => {
      if (cancelledStepPending && request.quote === frag2) {
        cancelledStepPending = false
        return new Promise<PdfEvidenceFuzzyMatchResult>((resolve) => {
          resolveCancelledStep = resolve
        })
      }
      return buildMockFuzzyMatchResponse(request)
    })
    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Find in PDF' }), {
      target: { value: 'Methods' },
    })
    expect(screen.queryByTestId('pdf-evidence-passage-controls')).not.toBeInTheDocument()
    resolveCancelledStep?.(createSinglePageFuzzyMatchResult(2, pages[1]!.textSegments.join(' '), frag2))

    // Subsequent evidence navigation works and native highlight reconciliation runs cleanly if PDF.js drops highlights.
    dispatchPDFViewerNavigateEvidence({
      ...hoverMultiCommand,
      mode: 'select',
      activeFragmentIndex: 2,
    })
    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.3')
    })
    const findCallsBeforeReconcile = eventBus.findQueries.length
    eventBus.dispatch('findbarclose', {})
    eventBus.dispatch('updatetextlayermatches', { pageIndex: 2 })
    await waitFor(() => {
      expect(eventBus.findQueries.length).toBeGreaterThan(findCallsBeforeReconcile)
    })
  })

  it('completes header updates when the same passage chip is double-clicked while delayed, and cancels in-flight steps when selecting unavailable-file evidence', async () => {
    vi.mocked(global.fetch).mockResolvedValue(new Response(null, { status: 200 }))

    const frag1 = 'First passage on page one.'
    const frag2 = 'Second passage on page two.'
    const frag3 = 'Third passage on page three.'
    const pages: MockPageSpec[] = [
      { pageNumber: 1, textSegments: ['Abstract', frag1] },
      { pageNumber: 2, textSegments: ['Methods', frag2] },
      { pageNumber: 3, textSegments: ['Results', frag3] },
    ]

    render(<PdfViewer />)
    showPaperFilesInViewer('doc-overlap', [
      singleMainPdfFile({ documentId: 'doc-overlap', displayName: 'overlap.pdf', pageCount: 3 }),
    ])
    await waitFor(() => {
      expect(screen.getByText('overlap.pdf')).toBeInTheDocument()
    })

    const { iframe, pdfViewer } = installMockPdfViewer({
      onFind: (query) => {
        for (let pageIdx = 0; pageIdx < pages.length; pageIdx += 1) {
          const text = pages[pageIdx]!.textSegments.join(' ')
          if (text.includes(query)) {
            return { state: 0, total: 1, current: 1, pageIdx }
          }
        }
        return { state: 1, total: 0, current: 0, pageIdx: null }
      },
      pages,
    })
    fireEvent.load(iframe)

    const multiCommand = buildNavigationCommandFromChatEvidenceRecord({
      entity: 'crb',
      verified_quote: `${frag1}\n\n${frag2}\n\n${frag3}`,
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-p1',
      file_id: MAIN_FILE_ID,
      source_fragments: [
        { span_id: 's1', chunk_id: 'c1', file_id: MAIN_FILE_ID, page: 1, section: 'Abstract', text: frag1 },
        { span_id: 's2', chunk_id: 'c2', file_id: MAIN_FILE_ID, page: 2, section: 'Methods', text: frag2 },
        { span_id: 's3', chunk_id: 'c3', file_id: MAIN_FILE_ID, page: 3, section: 'Results', text: frag3 },
      ],
    })

    dispatchPDFViewerNavigateEvidence(multiCommand)
    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('1 / 3')
    })

    // 1) Double-clicking the same passage 2 chip while the first matcher call is still delayed must still update header to 2 / 3 · p.2.
    const delayedPassage2Resolvers: Array<(value: PdfEvidenceFuzzyMatchResult) => void> = []
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => {
      if (request.quote === frag2) {
        return new Promise<PdfEvidenceFuzzyMatchResult>((resolve) => {
          delayedPassage2Resolvers.push(resolve)
        })
      }
      return buildMockFuzzyMatchResponse(request)
    })

    dispatchPDFViewerNavigateEvidence({ ...multiCommand, activeFragmentIndex: 1 })
    await waitFor(() => {
      expect(delayedPassage2Resolvers).toHaveLength(1)
    })
    dispatchPDFViewerNavigateEvidence({ ...multiCommand, activeFragmentIndex: 1 })
    await waitFor(() => {
      expect(delayedPassage2Resolvers).toHaveLength(2)
    })

    const passage2Result = createSinglePageFuzzyMatchResult(2, pages[1]!.textSegments.join(' '), frag2)
    delayedPassage2Resolvers[0]!(passage2Result)
    delayedPassage2Resolvers[1]!(passage2Result)

    await waitFor(() => {
      expect(screen.getByTestId('pdf-evidence-passage-counter')).toHaveTextContent('2 / 3')
    })
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent('Exact quote · p.2')
    expect(pdfViewer.currentPageNumber).toBe(2)

    // 2) Clicking Next (passage 3 in flight) then immediately selecting no-file evidence must cancel passage 3 so it cannot move the PDF past the unresolved banner.
    let resolveInFlightPassage3!: (value: PdfEvidenceFuzzyMatchResult) => void
    vi.mocked(fuzzyMatchPdfEvidenceQuote).mockImplementation(async (request) => {
      if (request.quote === frag3) {
        return new Promise<PdfEvidenceFuzzyMatchResult>((resolve) => {
          resolveInFlightPassage3 = resolve
        })
      }
      return buildMockFuzzyMatchResponse(request)
    })

    fireEvent.click(screen.getByRole('button', { name: 'Next evidence passage' }))
    await waitFor(() => {
      expect(resolveInFlightPassage3).toBeDefined()
    })

    dispatchPDFViewerNavigateEvidence(buildNavigationCommandFromChatEvidenceRecord({
      entity: 'legacy',
      verified_quote: 'Pre-files evidence quote.',
      page: 1,
      section: 'Abstract',
      chunk_id: 'chunk-legacy',
      file_id: undefined,
    }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('This evidence was saved before files were recorded')
    })
    expect(screen.queryByTestId('pdf-evidence-passage-controls')).not.toBeInTheDocument()

    resolveInFlightPassage3(createSinglePageFuzzyMatchResult(3, pages[2]!.textSegments.join(' '), frag3))
    await new Promise((resolve) => setTimeout(resolve, 35))

    expect(pdfViewer.currentPageNumber).toBe(2)
    expect(screen.getByRole('alert')).toHaveTextContent('This evidence was saved before files were recorded')
    expect(screen.getByTestId('pdf-evidence-status-pill')).toHaveTextContent(/^Unresolved$/)
  })
})
