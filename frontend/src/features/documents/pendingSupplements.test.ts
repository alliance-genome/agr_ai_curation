import { describe, expect, it } from 'vitest'

import type { PendingSupplement } from '@/components/pdfViewer/viewerFiles'
import {
  extractPendingSupplementsFromExtractionResults,
  formatBatchRunCombinedPendingSupplementsNote,
  formatBatchRunPendingSupplementsNote,
  formatBatchSetupPendingSupplementsWarning,
  formatCurationHeaderPendingLabel,
  formatCurationPendingSupplementsWarning,
  formatFlowPendingSupplementsWarning,
  formatPendingSupplementNames,
  pendingSupplementStateLabel,
} from './pendingSupplements'

const WAITING_S1: PendingSupplement = {
  pending_key: '1111111111111111',
  display_name: 'Table_S1.xlsx',
  state: 'waiting',
  pause_reason: null,
}
const ADDING_S2: PendingSupplement = {
  pending_key: '2222222222222222',
  display_name: 'Figure_S2.pdf',
  state: 'adding',
  pause_reason: null,
}
const PAUSED_AUTH: PendingSupplement = {
  pending_key: '3333333333333333',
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

  it('lists all bounded pending supplement names without arbitrary truncation caps', () => {
    expect(formatPendingSupplementNames([WAITING_S1, ADDING_S2, PAUSED_AUTH])).toBe(
      'Table_S1.xlsx, Figure_S2.pdf, Dataset_S3.csv',
    )
    expect(formatPendingSupplementNames([{ display_name: null, state: 'waiting', pause_reason: null }])).toBe(
      'Unnamed file',
    )
  })

  it('formats Flow and Batch warnings accurately, including combined live and historical notes', () => {
    expect(formatFlowPendingSupplementsWarning([WAITING_S1])).toBe(
      '1 supplement is still converting and will not be included in this flow run (Table_S1.xlsx).',
    )
    expect(formatBatchSetupPendingSupplementsWarning([WAITING_S1, ADDING_S2])).toBe(
      '2 supplements are still pending — not included in this run (Table_S1.xlsx, Figure_S2.pdf).',
    )
    expect(formatBatchRunPendingSupplementsNote([WAITING_S1], 'at_extraction')).toBe(
      '1 supplement was pending for this extraction and was not read (Table_S1.xlsx)',
    )
    expect(
      formatBatchRunCombinedPendingSupplementsNote([WAITING_S1], [WAITING_S1, ADDING_S2]),
    ).toBe(
      '1 supplement is still converting (Table_S1.xlsx); 1 supplement was pending for this extraction and was not read (Figure_S2.pdf)',
    )
  })

  it('combines live pending and extraction-time unread supplements with factual wording', () => {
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
    expect(combined).toContain('1 other supplement was pending for this extraction and was not read (Figure_S2.pdf)')
    expect(combined).not.toContain('finished after extraction')

    const paused = formatCurationPendingSupplementsWarning([PAUSED_AUTH], [])
    expect(paused).toContain('Resume the wait in PDF Jobs to finish adding them.')
  })

  it('deduplicates losslessly on pending_key and omits files read by a later extraction result', () => {
    const extracted = extractPendingSupplementsFromExtractionResults([
      {
        metadata: {
          pending_supplements_at_extraction: [
            { pending_key: 'k-same-1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
            { pending_key: 'k-same-2', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
            { pending_key: 'k-later-read', display_name: 'Figure_S2.pdf', state: 'waiting', pause_reason: null },
            { pending_key: 'k-unnamed', display_name: null, state: 'waiting', pause_reason: null },
          ],
        },
        files_read: [{ role: 'main', file_name: 'paper.pdf' }],
      },
      {
        metadata: {
          pending_supplements_at_extraction: [
            { pending_key: 'k-unnamed', display_name: null, state: 'adding', pause_reason: null },
          ],
        },
        files_read: [
          { role: 'main', file_name: 'paper.pdf' },
          { role: 'supplement', file_name: 'Figure_S2.pdf' },
        ],
      },
    ])

    expect(extracted).toEqual([
      { pending_key: 'k-same-1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
      { pending_key: 'k-same-2', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
      { pending_key: 'k-unnamed', display_name: null, state: 'waiting', pause_reason: null },
    ])
  })
})
