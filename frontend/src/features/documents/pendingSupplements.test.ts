import { describe, expect, it } from 'vitest'

import type { PendingSupplement } from '@/components/pdfViewer/viewerFiles'
import {
  extractPendingSupplementsFromExtractionResults,
  formatBatchRunPendingSupplementsNote,
  formatBatchSetupPendingSupplementsWarning,
  formatCurationHeaderPendingLabel,
  formatCurationPendingSupplementsWarning,
  formatFlowPendingSupplementsWarning,
  formatPendingSupplementNames,
  pendingSupplementStateLabel,
} from './pendingSupplements'

const WAITING_S1: PendingSupplement = {
  display_name: 'Table_S1.xlsx',
  state: 'waiting',
  pause_reason: null,
}
const ADDING_S2: PendingSupplement = {
  display_name: 'Figure_S2.pdf',
  state: 'adding',
  pause_reason: null,
}
const PAUSED_AUTH: PendingSupplement = {
  display_name: 'Dataset_S3.csv',
  state: 'paused',
  pause_reason: 'auth_expired',
}

describe('pendingSupplements helpers', () => {
  it('formats state labels including paused auth vs restart reasons', () => {
    expect(pendingSupplementStateLabel(WAITING_S1)).toBe('Converting')
    expect(pendingSupplementStateLabel(ADDING_S2)).toBe('Adding')
    expect(pendingSupplementStateLabel({ state: 'queued', pause_reason: null })).toBe('Queued')
    expect(pendingSupplementStateLabel(PAUSED_AUTH)).toBe('Paused (sign in to resume)')
    expect(
      pendingSupplementStateLabel({
        state: 'paused',
        pause_reason: 'backend_restart',
      }),
    ).toBe('Paused (resume to continue)')
  })

  it('truncates long lists of pending supplement names cleanly', () => {
    expect(formatPendingSupplementNames([WAITING_S1, ADDING_S2, PAUSED_AUTH], 2)).toBe(
      'Table_S1.xlsx, Figure_S2.pdf, and 1 more',
    )
    expect(formatPendingSupplementNames([{ display_name: null, state: 'waiting', pause_reason: null }])).toBe(
      'Unnamed file',
    )
  })

  it('formats Flow and Batch warnings accurately', () => {
    expect(formatFlowPendingSupplementsWarning([WAITING_S1])).toBe(
      '1 supplement is still converting and will not be included in this flow run (Table_S1.xlsx).',
    )
    expect(formatBatchSetupPendingSupplementsWarning([WAITING_S1, ADDING_S2])).toBe(
      '2 supplements are still pending — not included in this run (Table_S1.xlsx, Figure_S2.pdf).',
    )
    expect(formatBatchRunPendingSupplementsNote([WAITING_S1], 'at_extraction')).toBe(
      '1 supplement was pending during extraction and was not read (Table_S1.xlsx)',
    )
  })

  it('combines live pending and extraction-time unread supplements in curation warnings', () => {
    expect(formatCurationPendingSupplementsWarning([], [])).toBeNull()
    expect(formatCurationHeaderPendingLabel([], [])).toBeNull()

    expect(formatCurationHeaderPendingLabel([WAITING_S1], [])).toBe('1 supplement pending')
    expect(formatCurationHeaderPendingLabel([], [WAITING_S1, ADDING_S2])).toBe(
      '2 supplements unread at extraction',
    )

    const combined = formatCurationPendingSupplementsWarning(
      [WAITING_S1],
      [WAITING_S1, ADDING_S2],
    )
    expect(combined).toContain('Table_S1.xlsx')
    expect(combined).toContain('1 other supplement finished after extraction and was not read (Figure_S2.pdf)')

    const paused = formatCurationPendingSupplementsWarning([PAUSED_AUTH], [])
    expect(paused).toContain('Resume the wait in PDF Jobs to finish adding them.')
  })

  it('extracts and deduplicates extraction-time pending supplements across multiple results', () => {
    const extracted = extractPendingSupplementsFromExtractionResults([
      {
        metadata: {
          pending_supplements_at_extraction: [
            { display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
            { display_name: null, state: 'waiting', pause_reason: null },
          ],
        },
      },
      {
        metadata: {
          pending_supplements_at_extraction: [
            { display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
            { display_name: 'Figure_S2.pdf', state: 'adding', pause_reason: null },
            { display_name: null, state: 'waiting', pause_reason: null },
          ],
        },
      },
    ])

    expect(extracted).toEqual([
      { display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
      { display_name: 'Figure_S2.pdf', state: 'adding', pause_reason: null },
      { display_name: null, state: 'waiting', pause_reason: null },
    ])
  })
})
