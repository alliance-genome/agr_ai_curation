import { describe, expect, it } from 'vitest'

import { render, screen } from '@/test/test-utils'
import { isEvidenceRecord } from '@/features/curation/evidenceRecordGuard'
import type { EvidenceRecord } from '@/features/curation/types'

import EvidenceQuote from './EvidenceQuote'

const pageLessSectionLess: EvidenceRecord = {
  entity: 'XS0401',
  verified_quote: 'Strain XS0401 was kept at 25 C.',
  page: null,
  section: null,
  chunk_id: 'chunk-36',
  file_id: 'aaaaaaaa-0000-0000-0000-000000000002',
  file_name: 'Table_S1.xlsx',
}

describe('EvidenceQuote location label', () => {
  it.each([true, false])('shows no location at all for evidence with no page and no section (interactive %s)', (interactive) => {
    const { container } = render(
      <EvidenceQuote evidenceRecord={pageLessSectionLess} borderColor="#000" interactive={interactive} />,
    )

    expect(screen.getByText(/Strain XS0401 was kept at 25 C\./)).toBeInTheDocument()
    expect(container.textContent).not.toMatch(/null|None|Unknown|Location unavailable|p\. /)
  })

  it('keeps historical text evidence without a file or page in the chat card', () => {
    const record = {
      entity: 'Sample', verified_quote: 'The original quote.', chunk_id: 'chunk-1',
      section: 'Results', page: null, historical_page_suppressed: true,
    }
    if (!isEvidenceRecord(record)) throw new Error('Chat history discarded the old quote')
    render(<EvidenceQuote evidenceRecord={record} borderColor="#000" interactive={false} />)

    expect(screen.getByText('Results')).toBeInTheDocument()
    expect(screen.getByText(/The original quote/)).toBeInTheDocument()
    expect(screen.queryByText(/p\. 1/)).not.toBeInTheDocument()
    expect(isEvidenceRecord({ ...record, historical_page_suppressed: false })).toBe(false)
  })

  it('shows only the page when the section is null', () => {
    render(<EvidenceQuote evidenceRecord={{ ...pageLessSectionLess, page: 4 }} borderColor="#000" interactive={false} />)

    expect(screen.getByText('p. 4')).toBeInTheDocument()
  })
})
