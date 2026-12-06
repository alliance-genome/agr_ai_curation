import { describe, expect, it } from 'vitest'

import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import {
  formatRelativeTimestamp,
  formatSessionDate,
  formatSessionTimestamp,
  getDocumentIdentifierLine,
} from './inventoryPresentation'

describe('inventoryPresentation', () => {
  describe('getDocumentIdentifierLine', () => {
    it('prepends the flow run id while still falling back to filename or document_id when nested', () => {
      const withFilename = getDocumentIdentifierLine(
        {
          flow_run_id: 'flow-42',
          document: {
            document_id: 'doc-42',
            files: [singleMainPdfFile({ documentId: 'doc-42' })],
            title: 'Nested filename paper',
            filename: 'nested-paper.pdf',
          },
        },
        { nested: true },
      )
      expect(withFilename).toBe('Flow flow-42 · nested-paper.pdf')

      const withDocumentIdOnly = getDocumentIdentifierLine(
        {
          flow_run_id: 'flow-99',
          document: {
            document_id: 'doc-99',
            files: [singleMainPdfFile({ documentId: 'doc-99' })],
            title: 'Nested doc-id paper',
          },
        },
        { nested: true },
      )
      expect(withDocumentIdOnly).toBe('Flow flow-99 · doc-99')
    })

    it('joins PMID and AGRKB reference_curie cleanly', () => {
      const line = getDocumentIdentifierLine({
        flow_run_id: null,
        document: {
          document_id: 'doc-1',
          files: [singleMainPdfFile({ documentId: 'doc-1' })],
          title: 'Reference paper',
          pmid: '123456',
          reference_curie: 'AGRKB:101000001',
        },
      })
      expect(line).toBe('PMID:123456 · AGRKB:101000001')
    })
  })

  describe('date and timestamp formatters', () => {
    it('returns safe fallback labels for null, undefined, and malformed date strings', () => {
      expect(formatSessionDate(null)).toBe('Not available')
      expect(formatSessionDate(undefined)).toBe('Not available')
      expect(formatSessionDate('not-a-date')).toBe('Not available')

      expect(formatSessionTimestamp(null)).toBe('Not available')
      expect(formatSessionTimestamp('invalid-timestamp')).toBe('Not available')

      expect(formatRelativeTimestamp(null)).toBe('Not started')
      expect(formatRelativeTimestamp(undefined)).toBe('Not started')
      expect(formatRelativeTimestamp('not-a-timestamp')).toBe('Not started')
    })

    it('formats valid ISO timestamps cleanly', () => {
      expect(formatSessionDate('2026-03-20T12:00:00Z')).toMatch(/Mar 20, 2026/)
      expect(formatSessionTimestamp('2026-03-20T12:00:00Z')).toMatch(/Mar 20, 2026/)
      expect(formatRelativeTimestamp('2026-03-20T12:00:00Z')).not.toBe('Not started')
    })
  })
})
