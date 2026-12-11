import { describe, expect, it } from 'vitest'

import {
  applyColumnSortAndFilters,
  columnSearchableText,
  distinctColumnValueOptions,
  EMPTY_COLUMN_VALUE_KEY,
  EMPTY_COLUMN_VALUE_LABEL,
  formatColumnFilterChipSummary,
  nextColumnSortState,
  pruneColumnFilters,
  pruneColumnSortState,
} from './gridColumnFilterSort'
import {
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  type HorizontalGridFieldCell,
  type HorizontalGridRow,
} from './horizontalGridModel'

function makeCell(overrides: Partial<HorizontalGridFieldCell> & { columnKey: string }): HorizontalGridFieldCell {
  return {
    fieldKey: overrides.columnKey,
    fieldPath: overrides.columnKey,
    hasField: true,
    value: null,
    displayText: null,
    displayPairs: [],
    resolution: null,
    resolutionDetails: [],
    resolutionLinesId: null,
    resolutionDescribedBy: [],
    curatorOverride: false,
    overrideDisagreements: [],
    overrideTargets: [],
    required: false,
    readOnly: false,
    staleValidation: false,
    state: 'resolved',
    fieldValidation: null,
    evidence: [],
    validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
    extractorComparison: null,
    ...overrides,
  }
}

function makeRow(
  candidateId: string,
  identityLabel: string,
  cells: HorizontalGridFieldCell[],
): HorizontalGridRow {
  return {
    candidateId,
    contextCell: {
      columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      value: {
        candidateId,
        objectId: candidateId,
        envelopeId: 'env-1',
        envelopeRevision: 1,
        objectType: 'DiseaseAnnotation',
        objectRole: 'curatable_unit',
        identityLabel,
        secondaryLabel: null,
        candidateStatus: 'pending',
        candidateSource: 'extracted',
        candidateMetadata: {},
        summaryFields: null,
        reviewRowMetadata: null,
        rationale: null,
      },
      evidence: [],
      validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
    },
    cells,
    evidence: [],
    validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
    unmappedEvidence: [],
    unmappedValidation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
  }
}

describe('gridColumnFilterSort', () => {
  const rows: HorizontalGridRow[] = [
    makeRow('r1', '<i>pax2a</i><sup>tm1</sup>', [
      makeCell({
        columnKey: 'col_disease',
        fieldPath: 'disease_annotation_object',
        displayText: "Parkinson's disease (DOID:14330)",
        displayPairs: [{ primaryLabel: "Parkinson's disease", identifierText: 'DOID:14330' }],
        resolution: {
          display_text: "Parkinson's disease (DOID:14330)",
          values: [
            {
              value_path: 'disease_annotation_object',
              display_text: "Parkinson's disease (DOID:14330)",
              primary_label: "Parkinson's disease",
              identifier_text: 'DOID:14330',
              mention: 'PD pathology',
              resolution_state: 'resolved',
              lookup_outcome: 'matched',
              lookup_result: 'Matched',
              override_disagreements: [],
              identity_field_paths: [],
              id_key: 'curie',
              label_key: 'name',
              validated_keys: [],
              stored_identity: {},
              container_protected: false,
              overridable: true,
            },
          ],
        },
      }),
      makeCell({ columnKey: 'col_relation', displayText: 'is model of' }),
    ]),
    makeRow('r2', '<i>dpp</i>', [
      makeCell({
        columnKey: 'col_disease',
        displayText: 'Alzheimer disease (DOID:10652)',
        displayPairs: [{ primaryLabel: 'Alzheimer disease', identifierText: 'DOID:10652' }],
      }),
      makeCell({ columnKey: 'col_relation', displayText: 'is implicated in' }),
    ]),
    makeRow('r3', '<i>zen2</i>', [
      makeCell({ columnKey: 'col_disease', hasField: false, displayText: null }),
      makeCell({ columnKey: 'col_relation', displayText: 'is model of' }),
    ]),
  ]

  it('cycles sort state cleanly none -> asc -> desc -> none', () => {
    const s1 = nextColumnSortState(null, 'col_disease')
    expect(s1).toEqual({ columnKey: 'col_disease', direction: 'asc' })
    const s2 = nextColumnSortState(s1, 'col_disease')
    expect(s2).toEqual({ columnKey: 'col_disease', direction: 'desc' })
    const s3 = nextColumnSortState(s2, 'col_disease')
    expect(s3).toBeNull()
    expect(nextColumnSortState(s1, 'col_relation')).toEqual({ columnKey: 'col_relation', direction: 'asc' })
  })

  it('sorts by plain text (stripping scientific markup) and always places empty cells last', () => {
    const ascDisease = applyColumnSortAndFilters(rows, { columnKey: 'col_disease', direction: 'asc' }, {})
    expect(ascDisease.map((row) => row.candidateId)).toEqual(['r2', 'r1', 'r3'])

    const descDisease = applyColumnSortAndFilters(rows, { columnKey: 'col_disease', direction: 'desc' }, {})
    expect(descDisease.map((row) => row.candidateId)).toEqual(['r1', 'r2', 'r3'])

    const ascObject = applyColumnSortAndFilters(
      rows,
      { columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY, direction: 'asc' },
      {},
    )
    expect(ascObject.map((row) => row.candidateId)).toEqual(['r2', 'r1', 'r3'])
  })

  it('matches type-to-filter across human-readable Name, CURIE/ID, and paper wording mention', () => {
    // Match by CURIE
    expect(
      applyColumnSortAndFilters(rows, null, {
        col_disease: { query: 'DOID:14330', selectedValues: [] },
      }).map((row) => row.candidateId),
    ).toEqual(['r1'])

    // Match by paper wording mention
    expect(
      applyColumnSortAndFilters(rows, null, {
        col_disease: { query: 'PD pathology', selectedValues: [] },
      }).map((row) => row.candidateId),
    ).toEqual(['r1'])

    // Match by human-readable label
    expect(
      applyColumnSortAndFilters(rows, null, {
        col_disease: { query: 'alzheimer', selectedValues: [] },
      }).map((row) => row.candidateId),
    ).toEqual(['r2'])

    // Match by displayed (Empty) label and joined multi-value pair label (popover/row parity)
    expect(
      applyColumnSortAndFilters(rows, null, {
        col_disease: { query: '(Empty)', selectedValues: [] },
      }).map((row) => row.candidateId),
    ).toEqual(['r3'])

    const multiRow = makeRow('r-multi', 'obj', [
      makeCell({
        columnKey: 'col_eco',
        displayText: 'IDA (ECO:0000314); IMP (ECO:0000315)',
        displayPairs: [
          { primaryLabel: 'IDA', identifierText: 'ECO:0000314' },
          { primaryLabel: 'IMP', identifierText: 'ECO:0000315' },
        ],
      }),
    ])
    expect(
      applyColumnSortAndFilters([multiRow], null, {
        col_eco: { query: 'IDA, IMP', selectedValues: [] },
      }).map((row) => row.candidateId),
    ).toEqual(['r-multi'])
  })

  it('computes distinct column options with cross-filtered counts and preserves checked items', () => {
    const options = distinctColumnValueOptions(rows, 'col_disease', {
      col_relation: { query: '', selectedValues: ['is model of'] },
    })
    expect(options).toMatchObject([
      {
        valueKey: "Parkinson's disease",
        label: "Parkinson's disease",
        identifierText: 'DOID:14330',
        count: 1,
      },
      {
        valueKey: EMPTY_COLUMN_VALUE_KEY,
        label: EMPTY_COLUMN_VALUE_LABEL,
        identifierText: null,
        count: 1,
      },
    ])
    expect(options[0]?.searchableText).toContain('pd pathology')
    expect(options[0]?.searchableText).toContain('doid:14330')

    // Already-selected value with 0 cross-filtered rows stays listed so it can be unchecked
    const withZeroChecked = distinctColumnValueOptions(rows, 'col_disease', {
      col_relation: { query: '', selectedValues: ['is model of'] },
      col_disease: { query: '', selectedValues: ['Alzheimer disease'] },
    })
    expect(withZeroChecked.find((opt) => opt.valueKey === 'Alzheimer disease')?.count).toBe(0)
  })

  it('formats concise active-filter chip summaries', () => {
    expect(formatColumnFilterChipSummary({ query: 'DOID', selectedValues: [] })).toBe('"DOID"')
    expect(
      formatColumnFilterChipSummary({
        query: '',
        selectedValues: ['Alpha', 'Beta', 'Gamma'],
      }),
    ).toBe('Alpha, Beta +1')
  })

  it('scopes columnSearchableText so sibling identity leaves do not inherit parent entity identifiers', () => {
    const taxonRow = makeRow('r-taxon', 'crb<sup>4</sup>', [
      makeCell({
        columnKey: 'col_taxon',
        fieldPath: 'allele_taxon',
        displayText: 'NCBITaxon:7227',
        displayPairs: [{ primaryLabel: 'Drosophila melanogaster', identifierText: 'NCBITaxon:7227' }],
        resolution: {
          display_text: 'NCBITaxon:7227',
          values: [
            {
              value_path: '',
              id_key: 'allele_curie',
              label_key: 'allele_symbol',
              mention: 'crb4',
              display_text: 'crb4 (ENT:1)',
              primary_label: 'crb<sup>4</sup>',
              identifier_text: 'ENT:1',
              resolution_state: 'resolved',
              lookup_outcome: 'matched',
              lookup_result: 'Matched',
              override_disagreements: [],
              identity_field_paths: [],
              validated_keys: [],
              stored_identity: {},
              container_protected: false,
              overridable: true,
            },
          ],
        },
      }),
    ])

    const haystack = columnSearchableText(taxonRow, 'col_taxon')
    expect(haystack).toContain('drosophila melanogaster')
    expect(haystack).toContain('ncbitaxon:7227')
    expect(haystack).not.toContain('ent:1')
    expect(haystack).not.toContain('crb4')
  })

  it('prunes sort and filter entries for removed columns', () => {
    const valid = new Set(['col_disease'])
    expect(pruneColumnSortState({ columnKey: 'col_relation', direction: 'asc' }, valid)).toBeNull()
    expect(pruneColumnSortState({ columnKey: 'col_disease', direction: 'desc' }, valid)).toEqual({
      columnKey: 'col_disease',
      direction: 'desc',
    })
    expect(
      pruneColumnFilters(
        {
          col_disease: { query: 'DOID', selectedValues: [] },
          col_relation: { query: 'model', selectedValues: [] },
        },
        valid,
      ),
    ).toEqual({
      col_disease: { query: 'DOID', selectedValues: [] },
    })
  })
})
