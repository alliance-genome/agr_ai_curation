import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import {
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  isResolutionValueScopedToField,
  type HorizontalGridFieldCell,
  type HorizontalGridRow,
} from './horizontalGridModel'

export type ColumnSortDirection = 'asc' | 'desc'

export interface ColumnSortState {
  columnKey: string
  direction: ColumnSortDirection
}

export interface ColumnFilterEntry {
  query: string
  selectedValues: string[]
}

export type ColumnFiltersState = Record<string, ColumnFilterEntry>

export interface DistinctColumnValueOption {
  /** Key stored in ColumnFilterEntry.selectedValues (empty string represents empty/unavailable). */
  valueKey: string
  /** Plain-text display label shown in the checkbox list. */
  label: string
  /** Optional subtle identifier text shown alongside the label when unambiguous. */
  identifierText: string | null
  /** Aggregated lowercase searchable text across matching rows in this bucket (names, IDs, mentions). */
  searchableText: string
  /** Number of rows matching this distinct value in the cross-filtered slice. */
  count: number
}

export const EMPTY_COLUMN_VALUE_KEY = ''
export const EMPTY_COLUMN_VALUE_LABEL = '(Empty)'

const NATURAL_COLLATOR = new Intl.Collator(undefined, {
  numeric: true,
  sensitivity: 'base',
})

function findFieldCell(row: HorizontalGridRow, columnKey: string): HorizontalGridFieldCell | null {
  return row.cells.find((cell) => cell.columnKey === columnKey) ?? null
}

/**
 * Plain-text display value used for Alliance-style sorting and distinct value bucketing.
 * Empty / unavailable cells return `''` so they consistently sort last in both directions.
 */
export function columnPlainDisplayValue(row: HorizontalGridRow, columnKey: string): string {
  if (columnKey === HORIZONTAL_GRID_CONTEXT_COLUMN_KEY) {
    return stripScientificMarkup(row.contextCell.value.identityLabel).trim()
  }

  const cell = findFieldCell(row, columnKey)
  if (!cell || !cell.hasField) {
    return ''
  }

  const pairs = cell.displayPairs ?? []
  if (pairs.length > 0) {
    return pairs
      .map((pair) => stripScientificMarkup(pair.primaryLabel).trim())
      .filter(Boolean)
      .join(', ')
  }

  if (cell.displayText === null) {
    return ''
  }

  return stripScientificMarkup(cell.displayText).trim()
}

function columnIdentifierHint(row: HorizontalGridRow, columnKey: string): string | null {
  if (columnKey === HORIZONTAL_GRID_CONTEXT_COLUMN_KEY) {
    return null
  }
  const cell = findFieldCell(row, columnKey)
  if (!cell || !cell.hasField) {
    return null
  }
  const pairs = cell.displayPairs ?? []
  if (pairs.length !== 1) {
    return null
  }
  return pairs[0]?.identifierText ?? null
}

/**
 * Full searchable string for column type-to-filter: combines plain display name,
 * paired CURIE/IDs, secondary context label, and paper-wording mentions.
 */
export function columnSearchableText(row: HorizontalGridRow, columnKey: string): string {
  if (columnKey === HORIZONTAL_GRID_CONTEXT_COLUMN_KEY) {
    const parts = [
      stripScientificMarkup(row.contextCell.value.identityLabel),
      row.contextCell.value.secondaryLabel ?? '',
      row.contextCell.value.objectType ?? '',
    ]
    return parts.filter(Boolean).join(' ').toLowerCase()
  }

  const cell = findFieldCell(row, columnKey)
  if (!cell || !cell.hasField) {
    return ''
  }

  const parts: string[] = []
  for (const pair of cell.displayPairs ?? []) {
    parts.push(stripScientificMarkup(pair.primaryLabel))
    if (pair.identifierText) {
      parts.push(pair.identifierText)
    }
  }
  if (cell.displayText) {
    parts.push(stripScientificMarkup(cell.displayText))
  }
  if (cell.resolution) {
    for (const val of cell.resolution.values) {
      if (
        cell.fieldPath
        && !isResolutionValueScopedToField(val, cell.fieldPath, { includeDescendants: true })
      ) {
        continue
      }
      if (val.mention) {
        parts.push(stripScientificMarkup(val.mention))
      }
      if (val.identifier_text) {
        parts.push(val.identifier_text)
      }
      if (val.primary_label) {
        parts.push(stripScientificMarkup(val.primary_label))
      }
    }
  }

  return parts.filter(Boolean).join(' ').toLowerCase()
}

export function isColumnFilterActive(entry: ColumnFilterEntry | undefined): boolean {
  if (!entry) {
    return false
  }
  return entry.query.trim().length > 0 || entry.selectedValues.length > 0
}

export function nextColumnSortState(
  current: ColumnSortState | null,
  columnKey: string,
): ColumnSortState | null {
  if (!current || current.columnKey !== columnKey) {
    return { columnKey, direction: 'asc' }
  }
  if (current.direction === 'asc') {
    return { columnKey, direction: 'desc' }
  }
  return null
}

function rowMatchesColumnFilter(
  row: HorizontalGridRow,
  columnKey: string,
  filter: ColumnFilterEntry,
): boolean {
  const valueKey = columnPlainDisplayValue(row, columnKey)
  if (filter.selectedValues.length > 0 && !filter.selectedValues.includes(valueKey)) {
    return false
  }

  const query = filter.query.trim().toLowerCase()
  if (query.length > 0) {
    const distinctLabel = (
      valueKey === EMPTY_COLUMN_VALUE_KEY ? EMPTY_COLUMN_VALUE_LABEL : valueKey
    ).toLowerCase()
    const haystack = columnSearchableText(row, columnKey)
    if (!haystack.includes(query) && !distinctLabel.includes(query)) {
      return false
    }
  }

  return true
}

/**
 * Filter rows by all active column filters, then sort by `sortState` (empty cells last).
 * Strictly client-side view transformation; never mutates input rows or model state.
 */
export function applyColumnSortAndFilters(
  rows: readonly HorizontalGridRow[],
  sortState: ColumnSortState | null,
  filters: ColumnFiltersState,
): HorizontalGridRow[] {
  const activeEntries = Object.entries(filters).filter(([, entry]) => isColumnFilterActive(entry))

  const filtered = activeEntries.length === 0
    ? [...rows]
    : rows.filter((row) => activeEntries.every(([columnKey, entry]) => rowMatchesColumnFilter(row, columnKey, entry)))

  if (!sortState) {
    return filtered
  }

  const { columnKey, direction } = sortState
  const factor = direction === 'asc' ? 1 : -1

  return filtered
    .map((row, index) => ({
      row,
      index,
      value: columnPlainDisplayValue(row, columnKey),
    }))
    .sort((left, right) => {
      const leftEmpty = left.value.length === 0
      const rightEmpty = right.value.length === 0
      if (leftEmpty && rightEmpty) {
        return left.index - right.index
      }
      if (leftEmpty) {
        return 1
      }
      if (rightEmpty) {
        return -1
      }
      const compared = NATURAL_COLLATOR.compare(left.value, right.value) * factor
      return compared !== 0 ? compared : left.index - right.index
    })
    .map((item) => item.row)
}

/**
 * Distinct values + counts for one column's filter popover, computed on rows filtered
 * by all OTHER active column filters (so cross-filtering reflects available options while
 * retaining any already-selected values so the curator can always uncheck them).
 */
export function distinctColumnValueOptions(
  rows: readonly HorizontalGridRow[],
  columnKey: string,
  allFilters: ColumnFiltersState,
): DistinctColumnValueOption[] {
  const otherFilters = Object.entries(allFilters).filter(
    ([key, entry]) => key !== columnKey && isColumnFilterActive(entry),
  )
  const sliceRows = otherFilters.length === 0
    ? rows
    : rows.filter((row) => otherFilters.every(([key, entry]) => rowMatchesColumnFilter(row, key, entry)))

  const buckets = new Map<string, {
    label: string
    identifierText: string | null
    ambiguousIdentifier: boolean
    searchableParts: Set<string>
    count: number
  }>()

  for (const row of sliceRows) {
    const valueKey = columnPlainDisplayValue(row, columnKey)
    const hint = columnIdentifierHint(row, columnKey)
    const rowSearchable = columnSearchableText(row, columnKey)
    const existing = buckets.get(valueKey)
    if (existing) {
      existing.count += 1
      if (rowSearchable) {
        existing.searchableParts.add(rowSearchable)
      }
      if (existing.identifierText !== hint) {
        existing.ambiguousIdentifier = true
        existing.identifierText = null
      }
    } else {
      const label = valueKey === EMPTY_COLUMN_VALUE_KEY ? EMPTY_COLUMN_VALUE_LABEL : valueKey
      const searchableParts = new Set<string>([label.toLowerCase()])
      if (rowSearchable) {
        searchableParts.add(rowSearchable)
      }
      buckets.set(valueKey, {
        label,
        identifierText: hint,
        ambiguousIdentifier: false,
        searchableParts,
        count: 1,
      })
    }
  }

  // Keep already-checked values visible even if cross-filtering reduced their count to 0.
  const currentSelected = allFilters[columnKey]?.selectedValues ?? []
  for (const selectedKey of currentSelected) {
    if (!buckets.has(selectedKey)) {
      const label = selectedKey === EMPTY_COLUMN_VALUE_KEY ? EMPTY_COLUMN_VALUE_LABEL : selectedKey
      buckets.set(selectedKey, {
        label,
        identifierText: null,
        ambiguousIdentifier: false,
        searchableParts: new Set<string>([label.toLowerCase()]),
        count: 0,
      })
    }
  }

  return [...buckets.entries()]
    .map(([valueKey, meta]) => ({
      valueKey,
      label: meta.label,
      identifierText: meta.ambiguousIdentifier ? null : meta.identifierText,
      searchableText: [...meta.searchableParts].join(' '),
      count: meta.count,
    }))
    .sort((left, right) => {
      if (left.valueKey === EMPTY_COLUMN_VALUE_KEY && right.valueKey !== EMPTY_COLUMN_VALUE_KEY) {
        return 1
      }
      if (right.valueKey === EMPTY_COLUMN_VALUE_KEY && left.valueKey !== EMPTY_COLUMN_VALUE_KEY) {
        return -1
      }
      return NATURAL_COLLATOR.compare(left.label, right.label)
    })
}

export function formatColumnFilterChipSummary(filter: ColumnFilterEntry): string {
  const parts: string[] = []
  const trimmedQuery = filter.query.trim()
  if (trimmedQuery) {
    parts.push(`"${trimmedQuery}"`)
  }
  if (filter.selectedValues.length > 0) {
    const labels = filter.selectedValues.map((value) => (
      value === EMPTY_COLUMN_VALUE_KEY ? EMPTY_COLUMN_VALUE_LABEL : value
    ))
    if (labels.length <= 2) {
      parts.push(labels.join(', '))
    } else {
      parts.push(`${labels[0]}, ${labels[1]} +${labels.length - 2}`)
    }
  }
  return parts.join(' & ')
}

export function pruneColumnSortState(
  sortState: ColumnSortState | null,
  validColumnKeys: ReadonlySet<string>,
): ColumnSortState | null {
  if (!sortState || validColumnKeys.has(sortState.columnKey)) {
    return sortState
  }
  return null
}

export function pruneColumnFilters(
  filters: ColumnFiltersState,
  validColumnKeys: ReadonlySet<string>,
): ColumnFiltersState {
  let changed = false
  const next: ColumnFiltersState = {}
  for (const [columnKey, entry] of Object.entries(filters)) {
    if (validColumnKeys.has(columnKey) && isColumnFilterActive(entry)) {
      next[columnKey] = entry
    } else {
      changed = true
    }
  }
  return changed ? next : filters
}
