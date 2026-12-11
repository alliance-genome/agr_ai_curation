import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import type { CurationHiddenRecord } from '../types'
import HiddenRecordsPanel from './HiddenRecordsPanel'

const sampleHiddenRecords: CurationHiddenRecord[] = [
  {
    candidate_id: 'cand-hidden-1',
    display_label: 'Widget Alpha',
    layout_hidden_by: {
      field_label: 'Widget type',
      value: 'Archived prototype',
    },
    envelope_id: 'env-1',
    envelope_revision: 1,
  },
  {
    candidate_id: 'cand-hidden-2',
    display_label: 'Widget Beta',
    layout_hidden_by: {
      field_label: '  Widget type  ',
      value: '  Placeholder kit  ',
    },
    envelope_id: 'env-1',
    envelope_revision: 1,
  },
  {
    candidate_id: 'cand-hidden-3',
    display_label: null,
    layout_hidden_by: {
      field_label: '   ',
      value: '   ',
    },
    envelope_id: 'env-2',
    envelope_revision: 2,
  },
]

describe('HiddenRecordsPanel', () => {
  it('renders nothing when there are no hidden records', () => {
    const { container } = render(<HiddenRecordsPanel records={[]} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('starts collapsed with the record count and reveals read-only rows with reasons when expanded', () => {
    render(<HiddenRecordsPanel records={sampleHiddenRecords} />)

    const region = screen.getByRole('region', { name: 'Hidden records' })
    const summaryButton = screen.getByRole('button', {
      name: "Hidden by this flow's layout (3)",
    })
    expect(summaryButton).toHaveAttribute('aria-expanded', 'false')

    fireEvent.click(summaryButton)
    expect(summaryButton).toHaveAttribute('aria-expanded', 'true')

    expect(within(region).getByText('Widget Alpha')).toBeInTheDocument()
    expect(within(region).getByText('Widget type: Archived prototype')).toBeInTheDocument()
    expect(within(region).getByText('Widget Beta')).toBeInTheDocument()
    expect(within(region).getByText('Widget type: Placeholder kit')).toBeInTheDocument()
    expect(within(region).getByText('cand-hidden-3')).toBeInTheDocument()
    expect(within(region).getByText('Hidden by flow layout')).toBeInTheDocument()

    // Read-only: only the accordion summary button exists; no row action buttons or inputs.
    expect(within(region).getAllByRole('button')).toHaveLength(1)
    expect(within(region).queryAllByRole('textbox')).toHaveLength(0)
  })

  it('explains that clean hidden supporting reference rows preserve submit reference links', () => {
    render(
      <HiddenRecordsPanel
        defaultExpanded
        records={[
          {
            candidate_id: 'cand-supp-1',
            display_label: "Parkinson's disease (DOID:14330)",
            layout_hidden_by: {
              field_label: 'Supporting reference',
              value: 'Disease Term',
            },
            envelope_id: 'env-1',
            envelope_revision: 1,
          },
        ]}
      />,
    )
    const region = screen.getByRole('region', { name: 'Hidden records' })
    expect(
      within(region).getByText(/Clean supporting reference rows still supply their reference links/i),
    ).toBeInTheDocument()
    expect(within(region).getByText('Supporting reference: Disease Term')).toBeInTheDocument()
  })
})
