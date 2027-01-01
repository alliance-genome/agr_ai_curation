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

  it('uses supporting-reference title and copy when all hidden records are clean supporting references', () => {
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
      screen.getByRole('button', { name: 'Supporting reference records (1)' }),
    ).toBeInTheDocument()
    expect(
      within(region).getByText(/Clean supporting reference rows still supply their reference links/i),
    ).toBeInTheDocument()
    expect(within(region).queryByText(/Curation Handoff step/i)).not.toBeInTheDocument()
    expect(within(region).getByText('Supporting reference: Disease Term')).toBeInTheDocument()
  })

  it('uses supporting-reference copy and surfaces unresolved status for supporting-only records', () => {
    render(
      <HiddenRecordsPanel
        defaultExpanded
        records={[
          {
            candidate_id: 'cand-ref-1',
            display_label: 'paper-reference-1',
            layout_hidden_by: {
              field_label: 'Supporting reference',
              value: 'Reference',
            },
            envelope_id: 'env-1',
            envelope_revision: 1,
            validation_state: 'error',
            validation_summary: 'Reference.reference_id is required by the domain pack.',
          },
          {
            candidate_id: 'cand-allele-1',
            display_label: 'crb[11A22]',
            layout_hidden_by: {
              field_label: 'Supporting reference',
              value: 'Allele',
            },
            envelope_id: 'env-1',
            envelope_revision: 1,
            validation_state: 'clear',
            validation_summary: null,
          },
        ]}
      />,
    )

    const region = screen.getByRole('region', { name: 'Hidden records' })
    expect(
      screen.getByRole('button', { name: 'Supporting reference records (2)' }),
    ).toBeInTheDocument()
    expect(
      within(region).getByText(/kept out of the main review table/i),
    ).toBeInTheDocument()
    expect(
      within(region).queryByText(/Curation Handoff step/i),
    ).not.toBeInTheDocument()
    expect(within(region).getByText('Unresolved')).toBeInTheDocument()
    expect(
      within(region).getByText('Reference.reference_id is required by the domain pack.'),
    ).toBeInTheDocument()
    expect(within(region).getByText('Supporting reference: Reference')).toBeInTheDocument()
    expect(within(region).getByText('Supporting reference: Allele')).toBeInTheDocument()
    // Read-only: still only the accordion summary button
    expect(within(region).getAllByRole('button')).toHaveLength(1)
  })

  it('uses flow-layout copy with supporting-link note when hide-rule and supporting records are mixed', () => {
    render(
      <HiddenRecordsPanel
        defaultExpanded
        records={[
          {
            candidate_id: 'cand-rule-1',
            display_label: 'Widget Archive',
            layout_hidden_by: {
              field_label: 'Widget type',
              value: 'Archived prototype',
            },
            envelope_id: 'env-1',
            envelope_revision: 1,
          },
          {
            candidate_id: 'cand-supp-1',
            display_label: 'paper-reference-1',
            layout_hidden_by: {
              field_label: 'Supporting reference',
              value: 'Reference',
            },
            envelope_id: 'env-1',
            envelope_revision: 1,
          },
        ]}
      />,
    )

    const region = screen.getByRole('region', { name: 'Hidden records' })
    expect(
      screen.getByRole('button', { name: "Hidden by this flow's layout (2)" }),
    ).toBeInTheDocument()
    expect(
      within(region).getByText(/Clean supporting reference rows still supply their reference links/i),
    ).toBeInTheDocument()
    expect(within(region).getByText(/Curation Handoff step/i)).toBeInTheDocument()
  })
})
