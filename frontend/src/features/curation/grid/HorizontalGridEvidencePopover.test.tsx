import { useState } from 'react'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'

import { UNNAMED_FILE_LABEL, type ViewerFile } from '@/components/pdfViewer/viewerFiles'
import {
  DOCUMENT_ID,
  FOUR_FILES_PAYLOAD,
  MAIN_FILE_ID,
  PDF_SUPPLEMENT_FILE_ID,
  TEXT_SUPPLEMENT_FILE_ID,
} from '@/components/pdfViewer/viewerFilesFixtures'
import type {
  CurationCandidate,
  CurationWorkspace,
  DomainEnvelopeEvidenceAnchorProjection,
} from '@/features/curation/types'
import {
  CurationWorkspaceProvider,
  type CurationWorkspaceContextValue,
} from '@/features/curation/workspace/CurationWorkspaceContext'
import type { UseAutosaveReturn } from '@/features/curation/workspace/useAutosave'
import theme from '@/theme'
import HorizontalGridEvidencePopover, {
  type HorizontalGridEvidencePopoverTarget,
} from './HorizontalGridEvidencePopover'
import InteractiveHorizontalCurationGrid from './InteractiveHorizontalCurationGrid'
import {
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  type HorizontalGridModel,
  type HorizontalGridValidationProjection,
} from './horizontalGridModel'

function makeProjection(
  overrides: Partial<DomainEnvelopeEvidenceAnchorProjection> = {},
): DomainEnvelopeEvidenceAnchorProjection {
  return {
    anchor_id: 'anchor-1',
    evidence_record_id: 'record-1',
    envelope_id: 'envelope-1',
    object_id: 'object-1',
    object_type: 'Allele',
    field_path: 'allele.symbol',
    envelope_revision: 1,
    document_id: DOCUMENT_ID,
    quote: 'Strain XS0401 exhibited strong temperature sensitivity.',
    page_number: null,
    page_label: null,
    chunk_id: 'chunk-1',
    chunk_ids: ['chunk-1'],
    section_title: null,
    subsection_title: null,
    figure_reference: null,
    table_reference: null,
    source_id: null,
    source_title: null,
    source_url: null,
    anchor: {
      anchor_kind: 'snippet',
      locator_quality: 'exact_quote',
      supports_decision: 'supports',
      snippet_text: 'Strain XS0401 exhibited strong temperature sensitivity.',
      sentence_text: 'Strain XS0401 exhibited strong temperature sensitivity.',
      viewer_search_text: 'Strain XS0401 exhibited strong temperature sensitivity.',
      chunk_ids: ['chunk-1'],
    },
    metadata: {},
    ...overrides,
  }
}

function renderPopover({
  documentFiles = FOUR_FILES_PAYLOAD.files,
  projections,
}: {
  documentFiles?: readonly ViewerFile[]
  projections: readonly DomainEnvelopeEvidenceAnchorProjection[]
}) {
  const anchorEl = document.createElement('button')
  document.body.appendChild(anchorEl)

  const target: HorizontalGridEvidencePopoverTarget = {
    anchorEl,
    canonicalFieldValue: null,
    extractorComparison: null,
    fieldLabel: 'Allele',
    fieldValue: 'XS0401',
    onEvidence: vi.fn(),
    projections,
    resolutionValues: [],
    sourceMention: null,
    state: 'resolved',
    validatorResolved: true,
    validationMessages: [],
  }

  const result = render(
    <ThemeProvider theme={theme}>
      <HorizontalGridEvidencePopover
        documentFiles={documentFiles}
        onClose={vi.fn()}
        target={target}
      />
    </ThemeProvider>,
  )

  return {
    ...result,
    cleanupAnchor: () => anchorEl.remove(),
  }
}

describe('HorizontalGridEvidencePopover file-name location line', () => {
  it('prefixes main-paper quotes with "Main paper" followed by location fields', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          file_id: MAIN_FILE_ID,
          page_number: 4,
          section_title: 'Results',
          figure_reference: 'Figure 2',
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const location = within(dialog).getByTestId('evidence-location')
    expect(location).toHaveTextContent('Main paper · Page 4 · Results · Figure 2')
    expect(location.textContent).not.toContain('made-up-paper.pdf')
    cleanupAnchor()
  })

  it('shows "Main paper" alone when a main-paper quote has no other location fields', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          file_id: MAIN_FILE_ID,
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const location = within(dialog).getByTestId('evidence-location')
    expect(location).toHaveTextContent(/^Main paper$/)
    cleanupAnchor()
  })

  it('prefixes supplement quotes with the supplement filename followed by location fields', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          anchor_id: 'anchor-sheet',
          file_id: TEXT_SUPPLEMENT_FILE_ID,
          section_title: 'Sheet 2',
        }),
        makeProjection({
          anchor_id: 'anchor-pdf-supp',
          file_id: PDF_SUPPLEMENT_FILE_ID,
          page_number: 3,
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const locations = within(dialog).getAllByTestId('evidence-location')
    expect(locations[0]).toHaveTextContent('Table_S1.xlsx · Sheet 2')
    expect(locations[1]).toHaveTextContent('Figure_S2.pdf · Page 3')
    cleanupAnchor()
  })

  it('shows the supplement filename alone when a supplement quote has no other location fields', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          file_id: TEXT_SUPPLEMENT_FILE_ID,
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const location = within(dialog).getByTestId('evidence-location')
    expect(location).toHaveTextContent(/^Table_S1\.xlsx$/)
    expect(within(location).queryByTestId('evidence-location-detail')).not.toBeInTheDocument()
    cleanupAnchor()
  })

  it('uses the neutral unnamed label when a supplement file has an empty display name', () => {
    const unnamedSupplement: ViewerFile = {
      ...FOUR_FILES_PAYLOAD.files[1]!,
      display_name: '   ',
    }
    const { cleanupAnchor } = renderPopover({
      documentFiles: [FOUR_FILES_PAYLOAD.files[0]!, unnamedSupplement],
      projections: [
        makeProjection({
          file_id: TEXT_SUPPLEMENT_FILE_ID,
          section_title: 'Sheet 1',
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    expect(within(dialog).getByTestId('evidence-location')).toHaveTextContent(
      `${UNNAMED_FILE_LABEL} · Sheet 1`,
    )
    cleanupAnchor()
  })

  it('leaves pre-0.12.0 records without file_id unchanged and never guesses Main paper', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          anchor_id: 'legacy-with-loc',
          page_number: 4,
          section_title: 'Results',
          figure_reference: 'Figure 2',
        }),
        makeProjection({
          anchor_id: 'legacy-no-loc',
        }),
        makeProjection({
          anchor_id: 'legacy-blank-file-id',
          file_id: '   ',
          page_number: 5,
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const locations = within(dialog).getAllByTestId('evidence-location')
    expect(locations[0]).toHaveTextContent(/^Page 4 · Results · Figure 2$/)
    expect(locations[1]).toHaveTextContent(/^Document location available through evidence focus$/)
    expect(locations[2]).toHaveTextContent(/^Page 5$/)
    for (const location of locations) {
      expect(location.textContent).not.toContain('Main paper')
    }
    cleanupAnchor()
  })

  it('surfaces an unavailable file explicitly when file_id does not match any paper file without guessing a file label', () => {
    const { cleanupAnchor } = renderPopover({
      projections: [
        makeProjection({
          anchor_id: 'unmatched-with-loc',
          file_id: 'ffffffff-0000-0000-0000-000000000099',
          page_number: 2,
          section_title: 'Methods',
          metadata: {
            source_record: {
              file_id: 'ffffffff-0000-0000-0000-000000000099',
              file_name: 'Unmatched_File.pdf',
            },
          },
        }),
        makeProjection({
          anchor_id: 'unmatched-no-loc',
          file_id: 'ffffffff-0000-0000-0000-000000000099',
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const locations = within(dialog).getAllByTestId('evidence-location')
    expect(locations[0]).toHaveTextContent(/^File unavailable · Page 2 · Methods$/)
    expect(locations[1]).toHaveTextContent(/^File unavailable$/)
    for (const location of locations) {
      expect(location.textContent).not.toContain('Main paper')
      expect(location.textContent).not.toContain('Unmatched_File.pdf')
      expect(location.textContent).not.toContain('Document location available through evidence focus')
    }
    cleanupAnchor()
  })

  it('truncates only a long supplement filename with ellipsis while keeping location segments visible and revealing the full filename on hover and keyboard focus', async () => {
    const user = userEvent.setup()
    const longFilename =
      'Supplementary_Dataset_2026_High_Throughput_Temperature_Sensitivity_Assay_Table_S12_Final.xlsx'
    const longSupplement: ViewerFile = {
      ...FOUR_FILES_PAYLOAD.files[1]!,
      display_name: longFilename,
    }

    const { cleanupAnchor } = renderPopover({
      documentFiles: [FOUR_FILES_PAYLOAD.files[0]!, longSupplement],
      projections: [
        makeProjection({
          file_id: TEXT_SUPPLEMENT_FILE_ID,
          section_title: 'Sheet 2',
          table_reference: 'Table S12',
        }),
      ],
    })

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    const location = within(dialog).getByTestId('evidence-location')
    const fileSegment = within(location).getByTestId('evidence-location-file')
    const detailSegment = within(location).getByTestId('evidence-location-detail')

    expect(location).toHaveTextContent(`${longFilename} · Sheet 2 · Table S12`)
    expect(fileSegment).toHaveTextContent(longFilename)
    expect(fileSegment).toHaveAttribute('tabindex', '0')
    expect(fileSegment).toHaveStyle({
      overflow: 'hidden',
      textOverflow: 'ellipsis',
      whiteSpace: 'nowrap',
      minWidth: '0',
    })
    expect(detailSegment).toHaveTextContent('Sheet 2 · Table S12')
    expect(detailSegment).not.toHaveStyle({ textOverflow: 'ellipsis' })

    expect(
      screen.queryByRole('tooltip', { name: longFilename }),
    ).not.toBeInTheDocument()

    await user.hover(fileSegment)
    const hoverTooltip = await screen.findByRole('tooltip', { name: longFilename })
    expect(hoverTooltip.textContent).toBe(longFilename)

    await user.unhover(fileSegment)
    await waitFor(() => {
      expect(
        screen.queryByRole('tooltip', { name: longFilename }),
      ).not.toBeInTheDocument()
    })

    // jsdom's selector engine throws on `:focus-visible`, which causes MUI's
    // isFocusVisible helper to always return false. Shim only `:focus-visible`
    // for this element so the test exercises MUI Tooltip's real onFocus/onBlur path.
    const nativeMatches = fileSegment.matches.bind(fileSegment)
    const matchesSpy = vi.spyOn(fileSegment, 'matches').mockImplementation((selector) => (
      selector === ':focus-visible'
        ? document.activeElement === fileSegment
        : nativeMatches(selector)
    ))
    try {
      const tabs = within(dialog).getAllByRole('tab')
      tabs.at(-1)!.focus()
      await user.tab()
      expect(fileSegment).toHaveFocus()
      const focusTooltip = await screen.findByRole('tooltip', { name: longFilename })
      expect(focusTooltip.textContent).toBe(longFilename)

      await user.tab()
      expect(fileSegment).not.toHaveFocus()
      await waitFor(() => {
        expect(
          screen.queryByRole('tooltip', { name: longFilename }),
        ).not.toBeInTheDocument()
      })
    } finally {
      matchesSpy.mockRestore()
    }

    cleanupAnchor()
  })

  it('switches between Evidence, Validation & Edit, and History tabs and supports field chips and Accept/Reject controls', async () => {
    const user = userEvent.setup()
    const onSelectSecondField = vi.fn()
    const onAccept = vi.fn()
    const onReject = vi.fn()
    const onEdit = vi.fn()

    render(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{
            candidateId: 'cand-1',
            sessionId: 'session-1',
            canonicalFieldValue: 'XS0401',
            extractorComparison: {
              fieldKey: 'proposed_allele',
              fieldPath: 'allele.proposed_symbol',
              label: 'Proposed allele',
              value: 'XS0401',
              outcome: 'confirmed',
            },
            fieldLabel: 'Allele',
            fieldValue: 'XS0401',
            onEvidence: vi.fn(),
            projections: [makeProjection({ file_id: MAIN_FILE_ID, page_number: 4 })],
            resolutionValues: [],
            sourceMention: 'XS0401',
            state: 'resolved',
            validatorResolved: true,
            validationMessages: [],
            recordTitle: 'Record Alpha',
            recordRationale: 'Direct experimental evidence.',
            candidateStatus: 'pending',
            canAccept: true,
            onAccept,
            onReject,
            canEdit: true,
            onEdit,
            fields: [
              { key: 'allele.symbol', label: 'Allele', state: 'resolved', active: true, onSelect: vi.fn() },
              { key: 'phenotype.term', label: 'Phenotype', state: 'needs-review', active: false, onSelect: onSelectSecondField },
            ],
          }}
        />
      </ThemeProvider>,
    )

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    expect(within(dialog).getByText('Record Alpha')).toBeInTheDocument()
    expect(within(dialog).getByText('Direct experimental evidence.')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Phenotype' }))
    expect(onSelectSecondField).toHaveBeenCalledTimes(1)

    await user.click(within(dialog).getByRole('button', { name: 'Accept' }))
    await user.click(within(dialog).getByRole('button', { name: 'Reject' }))
    expect(onAccept).toHaveBeenCalledTimes(1)
    expect(onReject).toHaveBeenCalledTimes(1)

    await user.click(within(dialog).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(dialog).getByTestId('horizontal-grid-extractor-comparison')).toBeInTheDocument()
    expect(within(dialog).getByTestId('horizontal-grid-current-status')).toHaveTextContent('Agent Validated')

    await user.click(within(dialog).getByRole('button', { name: /Edit \/ override field/i }))
    expect(onEdit).toHaveBeenCalledTimes(1)
  })

  it('preserves the active tab across target re-renders and ignores Escape while a modal dialog is open', async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    const baseTarget: HorizontalGridEvidencePopoverTarget = {
      candidateId: 'cand-1',
      sessionId: 'session-1',
      canonicalFieldValue: 'XS0401',
      extractorComparison: null,
      fieldLabel: 'Allele',
      fieldValue: 'XS0401',
      onEvidence: vi.fn(),
      projections: [makeProjection({ file_id: MAIN_FILE_ID, page_number: 4 })],
      resolutionValues: [],
      sourceMention: 'XS0401',
      state: 'resolved',
      validatorResolved: true,
      validationMessages: [],
      initialTab: 'evidence',
      tabRequestId: 1,
    }

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={onClose}
          target={baseTarget}
        />
      </ThemeProvider>,
    )

    const dialog = screen.getByRole('dialog', { name: 'Allele: XS0401' })
    await user.click(within(dialog).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(dialog).getByRole('tab', { name: 'Validation & Edit' })).toHaveAttribute(
      'aria-selected',
      'true',
    )

    // Re-render with a fresh target object carrying the same tabRequestId (simulating field chip or pending state update)
    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={onClose}
          target={{ ...baseTarget, fieldLabel: 'Phenotype', fieldValue: 'Sensitive', decisionPending: true }}
        />
      </ThemeProvider>,
    )
    expect(screen.getByRole('tab', { name: 'Validation & Edit' })).toHaveAttribute('aria-selected', 'true')

    // Simulate a modal or popover dialog open above the Inspector: Escape must not close the Inspector
    const modalEl = document.createElement('div')
    modalEl.setAttribute('role', 'dialog')
    document.body.appendChild(modalEl)
    try {
      await user.keyboard('{Escape}')
      expect(onClose).not.toHaveBeenCalled()
    } finally {
      modalEl.remove()
    }

    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('renders record-level scope with full rationale above labeled row evidence and handles empty record evidence', async () => {
    const user = userEvent.setup()
    const onEvidence = vi.fn()
    const objectProjection = makeProjection({
      anchor_id: 'anchor-obj',
      field_path: null,
      file_id: MAIN_FILE_ID,
      page_number: 2,
      quote: 'Object-level mention from introduction.',
    })
    const secondFieldProjection = makeProjection({
      anchor_id: 'anchor-second',
      field_path: 'phenotype.term',
      file_id: TEXT_SUPPLEMENT_FILE_ID,
      section_title: 'Sheet 1',
      quote: 'Phenotype evidence from supplementary table.',
    })
    const fullRationale = 'Detailed multi-sentence rationale explaining the extraction decision and supporting evidence across fields.'

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{
            scope: 'record',
            candidateId: 'cand-1',
            sessionId: 'session-1',
            canonicalFieldValue: null,
            extractorComparison: null,
            fieldLabel: 'Record',
            fieldValue: 'XS0401',
            recordTitle: 'XS0401',
            recordSubtitle: 'Allele',
            recordRationale: fullRationale,
            onEvidence,
            projections: [objectProjection, secondFieldProjection],
            projectionLabels: {
              'anchor-obj': 'Object evidence',
              'anchor-second': 'Phenotype',
            },
            resolutionValues: [],
            sourceMention: 'XS0401',
            state: 'resolved',
            validatorResolved: false,
            validationMessages: [],
          }}
        />
      </ThemeProvider>,
    )

    const dialog = screen.getByRole('dialog', { name: 'XS0401' })
    expect(within(dialog).getByText('Record · Allele')).toBeInTheDocument()
    const rationale = within(dialog).getByTestId('inspector-record-rationale')
    expect(rationale).toHaveTextContent(fullRationale)
    const evidenceHeading = within(dialog).getByText('Record evidence from the paper')
    expect(rationale.compareDocumentPosition(evidenceHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    const sourceLabels = within(dialog).getAllByTestId('evidence-projection-source')
    expect(sourceLabels.map((el) => el.textContent)).toEqual(['Object evidence', 'Phenotype'])
    expect(within(dialog).getByText('Object-level mention from introduction.')).toBeInTheDocument()
    expect(within(dialog).getByText('Phenotype evidence from supplementary table.')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Focus evidence 2 for Phenotype in paper' }))
    expect(onEvidence).toHaveBeenCalledWith(secondFieldProjection)

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{
            scope: 'record',
            candidateId: 'cand-1',
            sessionId: 'session-1',
            canonicalFieldValue: null,
            extractorComparison: null,
            fieldLabel: 'Record',
            fieldValue: '<i>crb</i><sup>4</sup>',
            recordTitle: '<i>crb</i><sup>4</sup>',
            recordRationale: fullRationale,
            onEvidence,
            projections: [],
            resolutionValues: [],
            sourceMention: '<i>crb</i><sup>4</sup>',
            state: null,
            validatorResolved: false,
            validationMessages: [],
          }}
        />
      </ThemeProvider>,
    )

    const formattedDialog = screen.getByRole('dialog', { name: 'crb4' })
    expect(formattedDialog.querySelector('i')?.textContent).toBe('crb')
    expect(formattedDialog.querySelector('sup')?.textContent).toBe('4')
    expect(formattedDialog.textContent).not.toContain('<i>')
    expect(within(formattedDialog).getByText('No evidence passages were recorded for this record.')).toBeInTheDocument()

    await user.click(within(formattedDialog).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(formattedDialog).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Not validated',
    )
  })

  it('shows Agent Validated vs Curator validated across override, accepted, and record scopes', () => {
    const baseTarget: HorizontalGridEvidencePopoverTarget = {
      scope: 'field',
      candidateId: 'cand-1',
      sessionId: 'session-1',
      canonicalFieldValue: 'XS0401',
      extractorComparison: null,
      fieldLabel: 'Allele',
      fieldValue: 'XS0401',
      onEvidence: vi.fn(),
      projections: [],
      resolutionValues: [],
      sourceMention: 'XS0401',
      state: 'resolved',
      curatorOverride: false,
      validatorResolved: true,
      validationMessages: [],
      candidateStatus: 'pending',
      initialTab: 'validation',
      tabRequestId: 1,
    }

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={baseTarget}
        />
      </ThemeProvider>,
    )

    expect(screen.getByTestId('horizontal-grid-current-status')).toHaveTextContent('Agent Validated')
    expect(screen.getByLabelText('Current status: Agent Validated')).toBeInTheDocument()

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{ ...baseTarget, curatorOverride: true }}
        />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('horizontal-grid-current-status')).toHaveTextContent('Curator validated')
    expect(screen.getByLabelText('Current status: Curator validated')).toBeInTheDocument()

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{ ...baseTarget, candidateStatus: 'accepted' }}
        />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('horizontal-grid-current-status')).toHaveTextContent('Curator validated')

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{ ...baseTarget, scope: 'record', fieldLabel: 'Record', candidateStatus: 'pending' }}
        />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('horizontal-grid-current-status')).toHaveTextContent('Agent Validated')

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{ ...baseTarget, scope: 'record', fieldLabel: 'Record', candidateStatus: 'accepted' }}
        />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('horizontal-grid-current-status')).toHaveTextContent('Curator validated')
  })

  it('renders persisted candidate_matches on unresolved Validation & Edit tab and hides them when resolved', () => {
    const unresolvedTarget: HorizontalGridEvidencePopoverTarget = {
      scope: 'field',
      candidateId: 'cand-1',
      sessionId: 'session-1',
      canonicalFieldValue: null,
      extractorComparison: null,
      fieldLabel: 'Allele label',
      fieldValue: 'UNRESOLVED',
      onEvidence: vi.fn(),
      projections: [],
      resolutionValues: [],
      sourceMention: 'Ai47',
      state: 'needs-review',
      curatorOverride: false,
      validatorResolved: false,
      validationMessages: ['Single candidate requires confirmation.'],
      candidateMatches: [
        {
          label: 'Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>',
          identifier: 'ENTITY:5750793',
          scientific_assessment: {
            disposition: 'plausible',
            explanation: 'Sole exact synonym hit for Ai47.',
          },
        },
      ],
      candidateStatus: 'pending',
      initialTab: 'validation',
      tabRequestId: 1,
    }

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={unresolvedTarget}
        />
      </ThemeProvider>,
    )

    const panel = screen.getByTestId('validator-candidate-matches')
    expect(within(panel).getByText('Validator candidate matches (1)')).toBeInTheDocument()
    expect(within(panel).getByText('ENTITY:5750793')).toBeInTheDocument()
    expect(within(panel).getByText('Plausible')).toBeInTheDocument()
    expect(panel.querySelector('sup')?.textContent).toBe('tm47(CAG-EGFP*)Hze')

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalGridEvidencePopover
          documentFiles={FOUR_FILES_PAYLOAD.files}
          onClose={vi.fn()}
          target={{ ...unresolvedTarget, state: 'resolved', validatorResolved: true }}
        />
      </ThemeProvider>,
    )
    expect(screen.queryByTestId('validator-candidate-matches')).not.toBeInTheDocument()
  })
})

describe('InteractiveHorizontalCurationGrid evidence popover file wiring', () => {
  it('passes session.document.files to the evidence popover for both field and context evidence', async () => {
    const user = userEvent.setup()
    const emptyValidation: HorizontalGridValidationProjection = {
      summaries: [],
      statuses: [],
      summaryCount: 0,
      findingCount: 0,
      openFindingCount: 0,
    }
    const fieldProjection = makeProjection({
      anchor_id: 'field-supp-evidence',
      file_id: TEXT_SUPPLEMENT_FILE_ID,
      section_title: 'Sheet 2',
    })
    const objectProjection = makeProjection({
      anchor_id: 'object-main-evidence',
      field_path: null,
      file_id: MAIN_FILE_ID,
      page_number: 4,
      section_title: 'Results',
      figure_reference: 'Figure 2',
    })

    const candidate: CurationCandidate = {
      candidate_id: 'candidate-1',
      session_id: 'session-1',
      source: 'extracted',
      status: 'pending',
      order: 0,
      adapter_key: 'allele',
      display_label: 'XS0401',
      projection_ref: {
        envelope_id: 'envelope-1',
        object_id: 'object-1',
        envelope_revision: 1,
      },
      draft: {
        draft_id: 'draft-1',
        candidate_id: 'candidate-1',
        adapter_key: 'allele',
        version: 1,
        fields: [
          {
            field_key: 'symbol',
            label: 'Allele symbol',
            value: 'XS0401',
            seed_value: 'XS0401',
            field_type: 'string',
            group_key: 'allele',
            group_label: 'Allele',
            order: 0,
            required: true,
            read_only: false,
            dirty: false,
            stale_validation: false,
            evidence_anchor_ids: ['field-supp-evidence'],
            validation_result: null,
            metadata: { source_field_path: 'allele.symbol' },
          },
        ],
        notes: null,
        created_at: '2026-11-28T00:00:00Z',
        updated_at: '2026-11-28T00:00:00Z',
        metadata: {},
      },
      evidence_anchors: [],
      evidence_anchor_projections: [fieldProjection, objectProjection],
      validation_summary_projections: [],
      validation: null,
      evidence_summary: null,
      created_at: '2026-11-28T00:00:00Z',
      updated_at: '2026-11-28T00:00:00Z',
      metadata: {},
    }

    const workspace: CurationWorkspace = {
      entity_tags: [],
      review_rows: [],
      session: {
        session_id: 'session-1',
        status: 'in_progress',
        adapter: { adapter_key: 'allele', display_label: 'Allele', metadata: {} },
        document: {
          document_id: DOCUMENT_ID,
          title: 'Made-up paper',
          files: FOUR_FILES_PAYLOAD.files,
        },
        progress: {
          total_candidates: 1,
          reviewed_candidates: 0,
          pending_candidates: 1,
          accepted_candidates: 0,
          rejected_candidates: 0,
          manual_candidates: 0,
        },
        current_candidate_id: null,
        prepared_at: '2026-11-28T00:00:00Z',
        warnings: [],
        tags: [],
        session_version: 1,
        extraction_results: [],
      },
      candidates: [candidate],
      active_candidate_id: null,
      queue_context: null,
      action_log: [],
      submission_history: [],
      saved_view_context: null,
    }

    const model: HorizontalGridModel = {
      columns: [
        {
          key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
          kind: 'context',
          fieldPath: null,
          label: 'Object',
          order: -1,
          required: false,
          readOnly: true,
          groupKey: null,
          groupLabel: null,
        },
        {
          key: 'field:symbol',
          kind: 'field',
          fieldPath: 'allele.symbol',
          label: 'Allele symbol',
          order: 0,
          required: true,
          readOnly: false,
          groupKey: 'allele',
          groupLabel: 'Allele',
        },
      ],
      rows: [
        {
          candidateId: 'candidate-1',
          contextCell: {
            columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
            value: {
              candidateId: 'candidate-1',
              objectId: 'object-1',
              envelopeId: 'envelope-1',
              envelopeRevision: 1,
              objectType: 'Allele',
              objectRole: null,
              identityLabel: 'XS0401',
              secondaryLabel: null,
              candidateStatus: 'pending',
              candidateSource: 'extracted',
              candidateMetadata: {},
              summaryFields: null,
              reviewRowMetadata: null,
              rationale: null,
            },
            evidence: [objectProjection],
            validation: emptyValidation,
          },
          cells: [
            {
              columnKey: 'field:symbol',
              fieldKey: 'symbol',
              fieldPath: 'allele.symbol',
              hasField: true,
              value: 'XS0401',
              displayText: 'XS0401',
              resolution: null,
              resolutionDetails: [],
              resolutionLinesId: null,
              resolutionDescribedBy: [],
              curatorOverride: false,
              overrideDisagreements: [],
              overrideTargets: [],
              required: true,
              readOnly: false,
              staleValidation: false,
              state: 'resolved',
              fieldValidation: null,
              evidence: [fieldProjection],
              validation: emptyValidation,
              extractorComparison: null,
            },
          ],
          evidence: [fieldProjection, objectProjection],
          validation: emptyValidation,
          unmappedEvidence: [],
          unmappedValidation: emptyValidation,
        },
      ],
    }

    const autosave: UseAutosaveReturn = {
      debounceMs: 2_500,
      dirtyFieldKeys: [],
      isDirty: false,
      hasPendingEdits: false,
      hasConflicts: false,
      fieldConflicts: [],
      isSaving: false,
      warning: null,
      queueFieldChange: vi.fn(),
      queueFieldChanges: vi.fn(),
      flush: vi.fn().mockResolvedValue(true),
      refreshFieldConflict: vi.fn().mockResolvedValue(false),
      confirmFieldConflict: vi.fn().mockResolvedValue(true),
      discardFieldConflict: vi.fn().mockResolvedValue(true),
      getFieldConflict: vi.fn().mockReturnValue(null),
      hasConflictsNow: vi.fn().mockReturnValue(false),
      isFieldPendingOrConflicted: vi.fn().mockReturnValue(false),
      wasFieldRejected: vi.fn().mockReturnValue(false),
      submitEnvelopeEdit: vi.fn().mockResolvedValue(undefined),
      clearWarning: vi.fn(),
    }

    function Harness() {
      const [currentWorkspace, setCurrentWorkspace] = useState(workspace)
      const [activeCandidateId, setActiveCandidateId] = useState<string | null>(null)
      const contextValue: CurationWorkspaceContextValue = {
        workspace: currentWorkspace,
        setWorkspace: setCurrentWorkspace,
        session: currentWorkspace.session,
        candidates: currentWorkspace.candidates,
        activeCandidateId,
        activeCandidate: currentWorkspace.candidates.find(
          (item) => item.candidate_id === activeCandidateId,
        ) ?? null,
        setActiveCandidate: (candidateId) => setActiveCandidateId(candidateId),
        autosave,
      }

      return (
        <ThemeProvider theme={theme}>
          <CurationWorkspaceProvider value={contextValue}>
            <InteractiveHorizontalCurationGrid model={model} />
          </CurationWorkspaceProvider>
        </ThemeProvider>
      )
    }

    render(<Harness />)

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Allele symbol:/,
    }))
    const fieldDialog = screen.getByRole('dialog', { name: /Allele symbol:/ })
    expect(within(fieldDialog).getByTestId('evidence-location')).toHaveTextContent(
      'Table_S1.xlsx · Sheet 2',
    )

    await user.click(screen.getByRole('button', {
      name: 'Show object evidence 1 for XS0401',
    }))
    const objectDialog = screen.getByRole('dialog', { name: /Object evidence:/ })
    expect(within(objectDialog).getByTestId('evidence-location')).toHaveTextContent(
      'Main paper · Page 4 · Results · Figure 2',
    )
  })
})
