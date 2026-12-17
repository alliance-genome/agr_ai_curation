import { describe, expect, it } from 'vitest'

import type { DomainEnvelopeReviewResolvedValue } from '@/features/curation/types'
import {
  formatHorizontalGridValue,
  horizontalGridOverrideText,
  horizontalGridResolvedStatusLabel,
} from './horizontalGridFormatting'

describe('horizontal grid formatting', () => {
  it('never shows a curator override record as part of a value', () => {
    expect(formatHorizontalGridValue({
      abbreviation: 'XB',
      mention: 'Xenbase',
      resolution_state: 'resolved',
      lookup_outcome: 'curator_override',
      curator_override: { actor_id: 'sub-1', at: '2026-09-23T20:00:00+00:00' },
    })).toBe('abbreviation: XB')
  })

  it('names the curator by display name, never by account id', () => {
    const value = {
      curator_override: { actor_id: 'sub-1', at: '2026-09-23T20:00:00+00:00' },
    } as DomainEnvelopeReviewResolvedValue
    expect(horizontalGridOverrideText(value)).toBe('Curator override on 2026-09-23 20:00 UTC')
    expect(horizontalGridOverrideText({
      ...value,
      curator_override: { ...value.curator_override!, actor_display_name: 'Pat Curator' },
    })).toBe('Curator override by Pat Curator on 2026-09-23 20:00 UTC')
  })

  it('applies declared value_labels to boolean values while keeping fallback text without them', () => {
    const labels = { false: 'Has data (Positive)', true: 'No data (Negative)' }
    expect(formatHorizontalGridValue(false, labels)).toBe('Has data (Positive)')
    expect(formatHorizontalGridValue(true, labels)).toBe('No data (Negative)')
    expect(formatHorizontalGridValue(false)).toBe('false')
    expect(formatHorizontalGridValue(true)).toBe('true')
  })

  it('distinguishes Agent Validated from Curator validated for resolved states', () => {
    expect(horizontalGridResolvedStatusLabel({ curatorOverride: false, candidateStatus: 'pending' })).toBe('Agent Validated')
    expect(horizontalGridResolvedStatusLabel({ curatorOverride: false, candidateStatus: 'rejected' })).toBe('Agent Validated')
    expect(horizontalGridResolvedStatusLabel({ curatorOverride: false })).toBe('Agent Validated')
    expect(horizontalGridResolvedStatusLabel({ curatorOverride: true, candidateStatus: 'pending' })).toBe('Curator validated')
    expect(horizontalGridResolvedStatusLabel({
      curatorOverride: false,
      extractorComparisonOutcome: 'overridden',
      candidateStatus: 'pending',
    })).toBe('Curator validated')
    expect(horizontalGridResolvedStatusLabel({ curatorOverride: false, candidateStatus: 'accepted' })).toBe('Curator validated')
  })
})
