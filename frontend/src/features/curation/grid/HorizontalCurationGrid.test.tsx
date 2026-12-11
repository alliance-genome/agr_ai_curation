import { fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import type { ComponentProps } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import theme, { createAppTheme } from '@/theme'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import HorizontalCurationGrid from './HorizontalCurationGrid'
import { formatHorizontalGridValue } from './horizontalGridFormatting'
import {
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  type HorizontalGridColumn,
  type HorizontalGridFieldCell,
  type HorizontalGridModel,
  type HorizontalGridRow,
  type HorizontalGridValidationProjection,
} from './horizontalGridModel'

const originalMatchMedia = window.matchMedia

const emptyValidation: HorizontalGridValidationProjection = {
  summaries: [],
  statuses: [],
  summaryCount: 0,
  findingCount: 0,
  openFindingCount: 0,
}

const columns: HorizontalGridColumn[] = [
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
    key: 'field:alpha',
    kind: 'field',
    fieldPath: 'alpha',
    label: 'Alpha',
    order: 0,
    required: true,
    readOnly: false,
    groupKey: 'main',
    groupLabel: 'Main fields',
  },
  {
    key: 'field:beta',
    kind: 'field',
    fieldPath: 'beta',
    label: 'Beta',
    order: 1,
    required: false,
    readOnly: false,
    groupKey: 'main',
    groupLabel: 'Main fields',
  },
  {
    key: 'field:gamma',
    kind: 'field',
    fieldPath: 'gamma',
    label: 'Gamma',
    order: 2,
    required: false,
    readOnly: true,
    groupKey: null,
    groupLabel: null,
  },
]

function fieldCell(
  columnKey: string,
  fieldPath: string,
  value: unknown,
  hasField = true,
  state: FieldStateKind = 'ai-unconfirmed',
): HorizontalGridFieldCell {
  return {
    columnKey,
    fieldKey: hasField ? fieldPath : null,
    fieldPath,
    hasField,
    value,
    displayText: hasField ? formatHorizontalGridValue(value) : null,
    resolution: null,
    resolutionDetails: [],
    resolutionLinesId: null,
    resolutionDescribedBy: [],
    required: hasField ? false : null,
    readOnly: hasField ? false : null,
    curatorOverride: false,
    overrideDisagreements: [],
    overrideTargets: [],
    staleValidation: hasField ? false : null,
    state: hasField ? state : null,
    fieldValidation: null,
    evidence: [],
    validation: emptyValidation,
    extractorComparison: null,
  }
}

function row(candidateId = 'candidate-1'): HorizontalGridRow {
  return {
    candidateId,
    contextCell: {
      columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      value: {
        candidateId,
        objectId: 'object-1',
        envelopeId: 'envelope-1',
        envelopeRevision: 1,
        objectType: 'DomainObject',
        objectRole: 'curatable_unit',
        identityLabel: 'Object one',
        secondaryLabel: 'Supporting context',
        candidateStatus: 'pending',
        candidateSource: 'extracted',
        candidateMetadata: {},
        summaryFields: [],
        reviewRowMetadata: {},
        rationale: null,
      },
      evidence: [],
      validation: emptyValidation,
    },
    cells: [
      fieldCell('field:alpha', 'alpha', 'Alpha value'),
      fieldCell('field:beta', 'beta', null, false),
      fieldCell('field:gamma', 'gamma', null),
    ],
    evidence: [],
    validation: emptyValidation,
    unmappedEvidence: [],
    unmappedValidation: emptyValidation,
  }
}

function model(rows: HorizontalGridRow[] = [row()]): HorizontalGridModel {
  return { columns, rows }
}

function renderGrid(
  gridModel = model(),
  props: Partial<ComponentProps<typeof HorizontalCurationGrid>> = {},
) {
  return render(
    <ThemeProvider theme={theme}>
      <HorizontalCurationGrid model={gridModel} {...props} />
    </ThemeProvider>,
  )
}

function displayedColumnKeys(): string[] {
  return within(screen.getByTestId('horizontal-grid-table'))
    .getAllByRole('columnheader')
    .map((header) => header.getAttribute('data-column-key') ?? 'actions')
}

afterEach(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: originalMatchMedia,
  })
})

describe('HorizontalCurationGrid', () => {
  it('shows the stored rationale in the row context and says when none was recorded', () => {
    const recorded = row()
    recorded.contextCell.value.rationale = { value: 'Knockdown removed the phenotype.' }
    const notRecorded = row('candidate-2')
    notRecorded.contextCell.value.rationale = { value: null }

    renderGrid(model([recorded, notRecorded, row('candidate-3')]))

    const rationaleLines = document.querySelectorAll('[data-slot="row-rationale"]')
    expect([...rationaleLines].map((line) => line.textContent)).toEqual([
      'Rationale: Knockdown removed the phenotype.',
      'Rationale: Not recorded',
    ])
  })

  it('shows validated values or UNRESOLVED, with the paper wording on its own line', () => {
    const gridRow = row()
    gridRow.cells[0] = {
      ...fieldCell('field:alpha', 'alpha', null),
      displayText: 'UNRESOLVED',
      resolution: {
        display_text: 'UNRESOLVED',
        values: [{
          value_path: 'alpha',
          display_text: 'UNRESOLVED',
          mention: 'the wording in the paper',
          resolution_state: 'unresolved',
          lookup_outcome: 'not_validated',
          lookup_result: 'Not validated yet',
          validator_explanation: 'Not validated yet.',
          validator_curator_message: null,
          override_disagreements: [],
          identity_field_paths: ['alpha'],
          id_key: 'curie',
          label_key: 'name',
          validated_keys: [],
          stored_identity: {},
          container_protected: false,
          overridable: true,
        }],
      },
    }
    gridRow.cells[0].resolutionDetails = gridRow.cells[0].resolution!.values
    gridRow.cells[0].resolutionLinesId = 'lines-alpha'
    gridRow.cells[0].resolutionDescribedBy = ['lines-alpha']
    gridRow.cells[2] = {
      ...fieldCell('field:gamma', 'gamma', { curie: 'ONT:1', name: 'term one' }),
    }

    renderGrid(model([gridRow]))

    const values = [...document.querySelectorAll('[data-slot="field-value"]')].map((node) => node.textContent)
    expect(values).toEqual(['UNRESOLVED', 'term one (ONT:1)'])
    expect(document.querySelector('[data-slot="field-paper-wording"]')).toHaveTextContent(
      'Paper wording: the wording in the paper',
    )
    expect(document.querySelector('[data-slot="field-lookup-result"]')).toHaveTextContent(
      'Lookup result: Not validated yet',
    )
    expect(screen.queryByText(/"curie"/)).not.toBeInTheDocument()
  })

  it('marks a curator override and shows an open validator disagreement', () => {
    const message = 'Validator disagrees with the curator override: its lookup result is Not found.'
    const gridRow = row()
    const value = {
      value_path: 'alpha',
      display_text: 'term one (ONT:1)',
      mention: 'the wording in the paper',
      resolution_state: 'resolved' as const,
      lookup_outcome: 'curator_override',
      lookup_result: 'Curator override',
      validator_explanation: null,
      validator_curator_message: null,
      curator_override: { actor_id: 'curator-1', at: '2026-09-23T20:00:00+00:00' },
      override_disagreements: [message],
      identity_field_paths: ['alpha'],
      id_key: 'curie',
      label_key: 'name',
      validated_keys: [],
      stored_identity: {},
      container_protected: false,
      overridable: true,
    }
    gridRow.cells[0] = {
      ...fieldCell('field:alpha', 'alpha', 'ONT:1', true, 'needs-review'),
      displayText: 'ONT:1',
      resolution: { display_text: 'ONT:1', values: [value] },
      resolutionDetails: [value],
      resolutionLinesId: 'lines-alpha',
      resolutionDescribedBy: ['lines-alpha'],
      curatorOverride: true,
      overrideDisagreements: [message],
    }

    renderGrid(model([gridRow]))

    expect(document.querySelector('[data-slot="field-override-badge"]')).toHaveTextContent('Curator override')
    expect(document.querySelector('[data-slot="field-override-disagreement"]')).toHaveTextContent(message)
  })

  it('renders clean cell padding without reserving permanent bottom action space and supports light mode', () => {
    const lightModel = model([
      {
        ...row(),
        cells: [
          fieldCell('field:alpha', 'alpha', 'Alpha value', true, 'needs-review'),
          fieldCell('field:beta', 'beta', 'Beta value', true, 'ai-unconfirmed'),
          fieldCell('field:gamma', 'gamma', 'Gamma value', true, 'resolved'),
        ],
      },
      {
        ...row('candidate-2'),
        cells: [
          fieldCell('field:alpha', 'alpha', 'Alpha value two', true, 'resolved'),
          fieldCell('field:beta', 'beta', 'Beta value two', true, 'resolved'),
          fieldCell('field:gamma', 'gamma', 'Gamma value two', true, 'resolved'),
        ],
      },
    ])

    render(
      <ThemeProvider theme={createAppTheme('light')}>
        <HorizontalCurationGrid
          model={lightModel}
          renderCellActions={() => <button type="button">Cell action</button>}
        />
      </ThemeProvider>,
    )

    expect(document.querySelector('[data-field-state="needs-review"]')).toHaveStyle({
      padding: '9px 10px',
    })
    expect(document.querySelector('[data-slot="cell-actions"]')).toHaveStyle({
      top: '4px',
      right: '4px',
      position: 'absolute',
    })
    expect(screen.getByRole('button', { name: 'Object is always pinned' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.queryByRole('button', { name: /Validation summary/i })).not.toBeInTheDocument()
  })

  it('marks accepted and rejected rows with semantic status attributes', () => {
    const acceptedRow = row('candidate-accepted')
    acceptedRow.contextCell.value.candidateStatus = 'accepted'
    const rejectedRow = row('candidate-rejected')
    rejectedRow.contextCell.value.candidateStatus = 'rejected'

    renderGrid(model([acceptedRow, rejectedRow]))

    const rows = screen.getAllByRole('row')
    expect(rows[1]).toHaveAttribute('data-candidate-status', 'accepted')
    expect(rows[2]).toHaveAttribute('data-candidate-status', 'rejected')
  })

  it('renders native table semantics, sticky edge columns, overflow access, and action slots', () => {
    renderGrid(model(), {
      renderCellActions: ({ column }) => <button type="button">Inspect {column.label}</button>,
      renderRowActions: (gridRow) => <button type="button">Review {gridRow.candidateId}</button>,
      selectedCandidateId: 'candidate-1',
    })

    expect(screen.getByRole('table', { name: 'Curation records arranged by field' })).toBeInTheDocument()
    expect(screen.getAllByRole('columnheader')).toHaveLength(5)
    expect(screen.getByRole('columnheader', { name: /Object/ })).toHaveAttribute('data-sticky', 'left')
    expect(screen.getByRole('columnheader', { name: 'Decision' })).toHaveAttribute(
      'data-sticky',
      'right',
    )
    expect(
      screen.getByRole('region', { name: 'Horizontally scrollable curation grid' }),
    ).toHaveAttribute('tabindex', '0')
    expect(screen.getByTestId('horizontal-curation-grid')).toHaveStyle({
      flex: '1 1 0%',
      minHeight: '0',
      minWidth: '0',
      overflow: 'hidden',
    })
    expect(screen.getByTestId('horizontal-grid-scroll-region')).toHaveStyle({
      flex: '1 1 0%',
      minHeight: '0',
      overflow: 'auto',
    })
    expect(screen.getByRole('button', { name: 'Inspect Alpha' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Review candidate-1' })).toBeInTheDocument()
    expect(screen.getByTestId('horizontal-grid-selected-record')).toHaveTextContent('Object one selected')

    const dataRowElement = screen.getAllByRole('row')[1]
    const dataRow = within(dataRowElement)
    expect(dataRowElement).toHaveAttribute('data-selected', 'true')
    const dataCells = dataRow.getAllByRole('cell')
    expect(dataRow.getByRole('rowheader')).toHaveAttribute('data-sticky', 'left')
    expect(dataCells.at(-1)).toHaveAttribute('data-sticky', 'right')
  })

  it('pins columns in interaction order and supports keyboard activation', async () => {
    const user = userEvent.setup()
    renderGrid()

    const betaPin = screen.getByRole('button', { name: 'Pin Beta column' })
    betaPin.focus()
    await user.keyboard('{Enter}')
    await user.click(screen.getByRole('button', { name: 'Pin Gamma column' }))

    expect(displayedColumnKeys()).toEqual([
      HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      'field:beta',
      'field:gamma',
      'field:alpha',
      'actions',
    ])
    expect(screen.getByRole('button', { name: 'Unpin Beta column' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.getByRole('status')).toHaveTextContent('Gamma column pinned beside Object')
  })

  it('filters stale pins when projection columns change', async () => {
    const user = userEvent.setup()
    const { rerender } = renderGrid()

    await user.click(screen.getByRole('button', { name: 'Pin Beta column' }))
    await user.click(screen.getByRole('button', { name: 'Pin Gamma column' }))

    const currentModel = model()
    const nextModel: HorizontalGridModel = {
      ...currentModel,
      columns: currentModel.columns.filter((column) => column.key !== 'field:beta'),
      rows: currentModel.rows.map((gridRow) => ({
        ...gridRow,
        cells: gridRow.cells.filter((cell) => cell.columnKey !== 'field:beta'),
      })),
    }
    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={nextModel} />
      </ThemeProvider>,
    )

    expect(displayedColumnKeys()).toEqual([
      HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      'field:gamma',
      'field:alpha',
      'actions',
    ])
    expect(screen.getByRole('columnheader', { name: /Gamma/ })).toHaveStyle({ left: '212px' })
  })

  it('supports controlled pinned column keys and clearing pins while keeping identity locked', async () => {
    const user = userEvent.setup()
    const onPinnedColumnKeysChange = vi.fn()
    const { rerender } = renderGrid(model(), {
      pinnedColumnKeys: ['field:alpha', 'field:beta'],
      onPinnedColumnKeysChange,
    })

    expect(displayedColumnKeys()).toEqual([
      HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      'field:alpha',
      'field:beta',
      'field:gamma',
      'actions',
    ])

    await user.click(screen.getByRole('button', { name: 'Unpin Alpha column' }))
    expect(onPinnedColumnKeysChange).toHaveBeenCalledWith(['field:beta'])

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={model()} pinnedColumnKeys={[]} />
      </ThemeProvider>,
    )

    expect(displayedColumnKeys()).toEqual([
      HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      'field:alpha',
      'field:beta',
      'field:gamma',
      'actions',
    ])
    expect(screen.getByLabelText('Object is always pinned')).toBeInTheDocument()
  })

  it('supports controlled comfortable and compact density modes', () => {
    const { rerender } = renderGrid(model(), { density: 'comfortable' })

    const root = screen.getByTestId('horizontal-curation-grid')
    expect(root).toHaveAttribute('data-density', 'comfortable')

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid density="compact" model={model()} />
      </ThemeProvider>,
    )
    expect(root).toHaveAttribute('data-density', 'compact')
  })

  it('supports arrow-key and Shift-plus-wheel horizontal navigation', () => {
    renderGrid()
    const scrollRegion = screen.getByTestId('horizontal-grid-scroll-region')

    fireEvent.keyDown(scrollRegion, { key: 'ArrowRight' })
    expect(scrollRegion.scrollLeft).toBe(176)

    const wheelEvent = new WheelEvent('wheel', {
      cancelable: true,
      deltaX: 0,
      deltaY: 60,
      shiftKey: true,
    })
    expect(scrollRegion.dispatchEvent(wheelEvent)).toBe(false)
    expect(wheelEvent.defaultPrevented).toBe(true)
    expect(scrollRegion.scrollLeft).toBe(236)

    fireEvent.keyDown(scrollRegion, { key: 'ArrowLeft' })
    expect(scrollRegion.scrollLeft).toBe(60)
  })

  it('uses reduced-motion presentation when the user requests it', () => {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query === '(prefers-reduced-motion: reduce)',
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    })

    renderGrid()

    expect(screen.getByTestId('horizontal-curation-grid')).toHaveAttribute(
      'data-reduced-motion',
      'true',
    )
    expect(screen.getByTestId('horizontal-grid-scroll-region')).toHaveStyle({ scrollBehavior: 'auto' })
  })

  it('distinguishes unavailable and empty cells and preserves an empty table shell', () => {
    const { rerender } = renderGrid()

    expect(screen.getByText('Not available')).toBeInTheDocument()
    expect(screen.getByLabelText('Empty value')).toHaveTextContent('—')

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={model([])} />
      </ThemeProvider>,
    )

    expect(screen.getByText('No curation rows')).toBeInTheDocument()
    expect(screen.getByRole('table')).toBeInTheDocument()
  })

  it('renders visually-hidden description and live status regions at 1px x 1px rather than 100%', () => {
    renderGrid()

    const description = screen.getByText(
      'Use Left and Right arrows, or Shift + wheel, to move across fields.',
    )
    const liveStatus = screen.getByRole('status')

    for (const element of [description, liveStatus]) {
      const computed = window.getComputedStyle(element)
      expect(computed.position).toBe('absolute')
      expect(computed.width).toBe('1px')
      expect(computed.height).toBe('1px')
      expect(computed.margin).toBe('-1px')
      expect(computed.width).not.toBe('100%')
      expect(computed.height).not.toBe('100%')
    }
  })

  it.each(['light', 'dark'] as const)(
    'shows the Needs attention header note with accessible contrast in %s mode only on returning columns',
    (mode) => {
      const attentionColumns: HorizontalGridColumn[] = [
        columns[0]!,
        columns[1]!,
        {
          ...columns[2]!,
          needsAttention: true,
        },
      ]
      const gridRow = row()
      const attentionModel: HorizontalGridModel = {
        columns: attentionColumns,
        rows: [
          {
            ...gridRow,
            cells: gridRow.cells.slice(0, 2),
          },
        ],
      }
      const modeTheme = createAppTheme(mode)

      render(
        <ThemeProvider theme={modeTheme}>
          <HorizontalCurationGrid model={attentionModel} />
        </ThemeProvider>,
      )

      const headers = screen.getAllByRole('columnheader')
      const alphaHeader = headers.find((header) => header.getAttribute('data-column-key') === 'field:alpha')
      const betaHeader = headers.find((header) => header.getAttribute('data-column-key') === 'field:beta')

      expect(alphaHeader).not.toHaveAttribute('data-needs-attention')
      expect(within(alphaHeader!).queryByText('Needs attention')).not.toBeInTheDocument()

      expect(betaHeader).toHaveAttribute('data-needs-attention', 'true')
      const needsAttentionNote = within(betaHeader!).getByText('Needs attention')
      expect(needsAttentionNote).toBeInTheDocument()
      expect(needsAttentionNote).toHaveStyle({
        color: mode === 'dark' ? modeTheme.palette.warning.light : '#8a5b0d',
      })
    },
  )

  it('supports Alliance-style per-column sort cycling, column filter popovers, and removable active chips', async () => {
    const user = userEvent.setup()
    const row1 = row('candidate-1')
    row1.cells[0] = fieldCell('field:alpha', 'alpha', 'Alpha value 1')
    const row2 = row('candidate-2')
    row2.cells[0] = fieldCell('field:alpha', 'alpha', 'Alpha value 2')
    const base = model([row1, row2])
    const initialIds = base.rows.map((item) => item.candidateId)
    renderGrid(base)

    // No active filter bar initially
    expect(screen.queryByTestId('grid-active-column-filters')).not.toBeInTheDocument()

    // Click Alpha header to sort A-Z -> Z-A -> clear
    const sortAlpha = screen.getByRole('button', { name: 'Sort by Alpha' })
    await user.click(sortAlpha)
    expect(screen.getByTestId('active-sort-chip-field:alpha')).toHaveTextContent('Sort: Alpha (A–Z)')
    const rowsAsc = screen.getAllByRole('row').slice(1).map((row) => row.getAttribute('data-candidate-id'))
    expect(rowsAsc).toEqual(['candidate-1', 'candidate-2'])

    await user.click(sortAlpha)
    expect(screen.getByTestId('active-sort-chip-field:alpha')).toHaveTextContent('Sort: Alpha (Z–A)')
    const rowsDesc = screen.getAllByRole('row').slice(1).map((row) => row.getAttribute('data-candidate-id'))
    expect(rowsDesc).toEqual(['candidate-2', 'candidate-1'])

    // Open Alpha filter popover, pick one distinct value, and click Done
    await user.click(screen.getByTestId('column-filter-btn-field:alpha'))
    const popover = await screen.findByTestId('column-filter-popover')
    await user.click(within(popover).getByRole('checkbox', { name: /Alpha value 2/i }))
    await user.click(within(popover).getByRole('button', { name: 'Done' }))

    expect(screen.getByTestId('grid-filtered-count')).toHaveTextContent('Showing 1 of 2')
    expect(screen.getByTestId('active-filter-chip-field:alpha')).toHaveTextContent('Alpha: Alpha value 2')
    expect(screen.getAllByRole('row').slice(1).map((row) => row.getAttribute('data-candidate-id'))).toEqual([
      'candidate-2',
    ])

    // Clear all restores original rows and removes chip bar; input model rows were never mutated
    await user.click(screen.getByRole('button', { name: 'Clear all' }))
    expect(screen.queryByTestId('grid-active-column-filters')).not.toBeInTheDocument()
    expect(screen.getAllByRole('row').slice(1).map((row) => row.getAttribute('data-candidate-id'))).toEqual(
      initialIds,
    )
    expect(base.rows.map((row) => row.candidateId)).toEqual(initialIds)
  })

  it('matches paper mentions and multi-value IDs inside ColumnFilterPopover (role=dialog) and prunes removed column filters', async () => {
    const user = userEvent.setup()
    const row1 = row('candidate-1')
    row1.contextCell.value.identityLabel = '<i>crb</i><sup>4</sup>'
    row1.cells[0] = {
      ...fieldCell('field:alpha', 'alpha', 'IDA; IMP'),
      displayPairs: [
        { primaryLabel: 'IDA', identifierText: 'ECO:0000314' },
        { primaryLabel: 'IMP', identifierText: 'ECO:0000315' },
      ],
      resolution: {
        display_text: 'IDA; IMP',
        values: [
          {
            value_path: 'alpha',
            mention: 'PD pathology wording',
            display_text: 'IDA',
            resolution_state: 'resolved',
            lookup_outcome: 'matched',
            lookup_result: 'Matched',
            override_disagreements: [],
            identity_field_paths: [],
            stored_identity: {},
            validated_keys: [],
            id_key: null,
            label_key: null,
            container_protected: false,
            overridable: true,
          },
        ],
      },
    }
    const row2 = row('candidate-2')
    row2.cells[0] = fieldCell('field:alpha', 'alpha', 'Other')
    const base = model([row1, row2])

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={base} selectedCandidateId="candidate-1" />
      </ThemeProvider>,
    )

    // Selected-record footer renders scientific markup cleanly without raw HTML tags
    expect(screen.getByTestId('horizontal-grid-selected-record').textContent).toBe('crb4 selected')

    // Filter popover uses role="dialog" and keeps matching options visible for mentions & multi-value CURIEs
    await user.click(screen.getByTestId('column-filter-btn-field:alpha'))
    const popover = await screen.findByRole('dialog', { name: 'Filter Alpha' })
    const filterInput = within(popover).getByRole('textbox', { name: 'Filter Alpha values' })

    await user.type(filterInput, 'PD pathology')
    expect(within(popover).queryByText('No distinct values match')).not.toBeInTheDocument()
    expect(within(popover).getByText('IDA, IMP')).toBeInTheDocument()

    await user.clear(filterInput)
    await user.type(filterInput, 'ECO:0000315')
    expect(within(popover).queryByText('No distinct values match')).not.toBeInTheDocument()
    expect(within(popover).getByText('IDA, IMP')).toBeInTheDocument()
    await user.click(within(popover).getByRole('button', { name: 'Done' }))

    expect(screen.getAllByRole('row').slice(1)).toHaveLength(1)

    // Removing the filtered column prunes its filter permanently; re-adding it shows all rows again
    const withoutAlpha: HorizontalGridModel = {
      columns: base.columns.filter((col) => col.key !== 'field:alpha'),
      rows: base.rows.map((r) => ({
        ...r,
        cells: r.cells.filter((cell) => cell.columnKey !== 'field:alpha'),
      })),
    }
    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={withoutAlpha} selectedCandidateId="candidate-1" />
      </ThemeProvider>,
    )
    expect(screen.getAllByRole('row').slice(1)).toHaveLength(2)

    rerender(
      <ThemeProvider theme={theme}>
        <HorizontalCurationGrid model={base} selectedCandidateId="candidate-1" />
      </ThemeProvider>,
    )
    expect(screen.queryByTestId('grid-active-column-filters')).not.toBeInTheDocument()
    expect(screen.getAllByRole('row').slice(1)).toHaveLength(2)
  })
})
