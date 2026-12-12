import {
  getCurationAdapterEditorPack,
  type CurationAdapterFieldLayoutEntry,
} from '@/features/curation/adapters'
import { fieldState, type FieldStateKind } from '@/features/curation/editor/fieldState'
import {
  resolveRenderAs,
  resolveValueLabelsFromMetadata,
} from '@/features/curation/editor/fieldRenderers'
import type {
  CurationCandidate,
  CurationCandidateSource,
  CurationCandidateStatus,
  CurationDraftField,
  CurationWorkspaceLayout,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeProjectionRef,
  DomainEnvelopeReviewFieldResolution,
  DomainEnvelopeReviewResolvedValue,
  DomainEnvelopeReviewRow,
  DomainEnvelopeReviewRowSummaryField,
  DomainEnvelopeValidationStatus,
  DomainEnvelopeValidationSummaryProjection,
  FieldValidationResult,
  FieldValidationStatus,
} from '@/features/curation/types'
import type { WorkspaceEnvelopeObjectReviewRow } from '@/features/curation/workspace/envelopeObjectReviewRows'
import { objectSelectorLabel } from '@/features/curation/workspace/objectSelector'
import { resolveEnvelopeFieldPath } from '@/features/curation/workspace/workspaceState'
import {
  formatHorizontalGridValue,
  HORIZONTAL_GRID_UNRESOLVED_TEXT,
} from './horizontalGridFormatting'
import {
  HORIZONTAL_GRID_RATIONALE_FIELD_PATH,
  isHorizontalGridDecisionField,
} from './horizontalGridReviewPolicy'

export const HORIZONTAL_GRID_CONTEXT_COLUMN_KEY = 'context'

export interface HorizontalGridColumn {
  key: string
  kind: 'context' | 'field'
  fieldPath: string | null
  label: string
  order: number
  required: boolean
  readOnly: boolean
  groupKey: string | null
  groupLabel: string | null
  needsAttention?: boolean
}

export interface HorizontalGridValidationProjection {
  summaries: DomainEnvelopeValidationSummaryProjection[]
  statuses: DomainEnvelopeValidationStatus[]
  summaryCount: number
  findingCount: number
  openFindingCount: number
}

export interface HorizontalGridRowContext {
  candidateId: string
  objectId: string | null
  envelopeId: string | null
  envelopeRevision: number | null
  objectType: string | null
  objectRole: string | null
  identityLabel: string
  secondaryLabel: string | null
  candidateStatus: CurationCandidateStatus
  candidateSource: CurationCandidateSource
  candidateMetadata: Record<string, unknown>
  summaryFields: DomainEnvelopeReviewRowSummaryField[] | null
  reviewRowMetadata: Record<string, unknown> | null
  // Null when the object type declares no rationale field; a declared field
  // without a stored value (records extracted before rationale existed) keeps
  // `value: null` so review can say it was not recorded.
  rationale: { value: string | null } | null
}

export interface HorizontalGridContextCell {
  columnKey: typeof HORIZONTAL_GRID_CONTEXT_COLUMN_KEY
  value: HorizontalGridRowContext
  evidence: DomainEnvelopeEvidenceAnchorProjection[]
  validation: HorizontalGridValidationProjection
}

export interface HorizontalGridDisplayPair {
  primaryLabel: string
  identifierText: string | null
}

export interface HorizontalGridFieldCell {
  columnKey: string
  fieldKey: string | null
  fieldPath: string
  hasField: boolean
  // The canonical field's stored value; never replaced by the extractor's.
  value: unknown
  // Main cell text: the validated value, UNRESOLVED, or the curator's own edit.
  displayText: string | null
  // Presentation-only coupled Name + ID pairs supplied by backend review projection (ALL-1915).
  displayPairs?: HorizontalGridDisplayPair[]
  // The field's values as extracted vs as validated, from the review row
  // regenerated for this revision (ALL-1283); null for fields without any.
  resolution: DomainEnvelopeReviewFieldResolution | null
  // The values whose paper wording and lookup result this cell shows: each
  // value's details appear once per row, on the first cell that shows it.
  resolutionDetails: DomainEnvelopeReviewResolvedValue[]
  // The id of this cell's resolution lines, when it shows any.
  resolutionLinesId: string | null
  // The resolution lines describing this cell's values, wherever they are shown.
  resolutionDescribedBy: string[]
  // A curator set this value's identity (a validation override).
  curatorOverride: boolean
  // Open warnings where a validator disagrees with the curator override.
  overrideDisagreements: string[]
  // The values a curator override from this cell can set, each in one atomic
  // identity edit: the cell's own value, or each element of a list cell.
  // Empty when the cell cannot override any.
  overrideTargets: DomainEnvelopeReviewResolvedValue[]
  // Server-declared controlled-vocabulary picker value paths belonging to this cell
  // (from review_row.metadata.cv_picker_paths, ALL-1917).
  cvPickerPaths?: string[]
  // Server-declared live typeahead picker value paths belonging to this cell
  // (from review_row.metadata.typeahead_picker_paths, ALL-1919).
  typeaheadPickerPaths?: string[]
  required: boolean | null
  readOnly: boolean | null
  staleValidation: boolean | null
  state: FieldStateKind | null
  fieldValidation: FieldValidationResult | null
  evidence: DomainEnvelopeEvidenceAnchorProjection[]
  validation: HorizontalGridValidationProjection
  extractorComparison: HorizontalGridExtractorComparison | null
}

export interface HorizontalGridExtractorComparison {
  fieldKey: string
  fieldPath: string
  label: string
  value: unknown
  outcome: 'confirmed' | 'different' | 'overridden' | 'unresolved'
}

export interface HorizontalGridRow {
  candidateId: string
  contextCell: HorizontalGridContextCell
  cells: HorizontalGridFieldCell[]
  evidence: DomainEnvelopeEvidenceAnchorProjection[]
  validation: HorizontalGridValidationProjection
  unmappedEvidence: DomainEnvelopeEvidenceAnchorProjection[]
  unmappedValidation: HorizontalGridValidationProjection
}

export interface HorizontalGridModel {
  columns: HorizontalGridColumn[]
  rows: HorizontalGridRow[]
}

export interface BuildHorizontalGridModelInput {
  candidates: readonly CurationCandidate[]
  envelopeReviewRows: readonly WorkspaceEnvelopeObjectReviewRow[]
  workspaceLayout?: CurationWorkspaceLayout | null
}

interface HorizontalGridSourceRow {
  candidate: CurationCandidate
  projectionRef: DomainEnvelopeProjectionRef | null
  reviewRow: DomainEnvelopeReviewRow | null
  resolutions: Map<string, DomainEnvelopeReviewFieldResolution>
  reviewFieldsByPath: Map<string, DomainEnvelopeReviewRowSummaryField>
  evidenceAnchors: DomainEnvelopeEvidenceAnchorProjection[]
  validationSummaries: DomainEnvelopeValidationSummaryProjection[]
}

interface FieldOccurrence {
  row: HorizontalGridSourceRow
  candidate: CurationCandidate
  field: CurationDraftField
  fieldPath: string
  label: string
  order: number
  groupKey: string | null
  groupLabel: string | null
}

const BLOCKING_FIELD_VALIDATION_STATUSES: ReadonlySet<FieldValidationStatus> = new Set([
  'ambiguous',
  'not_found',
  'invalid_format',
  'conflict',
  'unresolved',
])

// Backend emits informational warnings on skipped fields (no finding targeted
// the field) and retains waived finding messages on overridden fields; neither
// should cause an omitted layout column to return as needing attention.
const NON_BLOCKING_WARNING_STATUSES: ReadonlySet<FieldValidationStatus> = new Set([
  'skipped',
  'overridden',
])

function divergenceTargetPath(field: CurationDraftField): string | null {
  if (resolveRenderAs(field) !== 'divergence') {
    return null
  }

  const fieldPath = resolveEnvelopeFieldPath(field)
  const segments = fieldPath.split('.')
  const fieldName = segments.at(-1)
  if (!fieldName?.startsWith('proposed_')) {
    return null
  }

  segments[segments.length - 1] = fieldName.slice('proposed_'.length)
  return segments.join('.')
}

function divergenceFieldForCanonicalPath(
  candidate: CurationCandidate,
  canonicalPath: string,
): CurationDraftField | null {
  return candidate.draft.fields.find(
    (field) => divergenceTargetPath(field) === canonicalPath,
  ) ?? null
}

function extractorComparison(
  candidate: CurationCandidate,
  canonicalField: CurationDraftField,
  canonicalPath: string,
  canonicalUnresolved: boolean,
): HorizontalGridExtractorComparison | null {
  const extractorField = divergenceFieldForCanonicalPath(candidate, canonicalPath)
  const extractorValue = extractorField?.value
  const formattedExtractorValue = formatHorizontalGridValue(extractorValue)
  if (!extractorField || formattedExtractorValue === null) {
    return null
  }

  // A stored canonical value that its resolution reads as unresolved (e.g. a
  // legacy, unverified value) is not a validator result to compare against.
  const formattedCanonicalValue = canonicalUnresolved
    ? null
    : formatHorizontalGridValue(canonicalField.value)
  return {
    fieldKey: extractorField.field_key,
    fieldPath: resolveEnvelopeFieldPath(extractorField),
    label: extractorField.label,
    value: extractorValue,
    outcome: formattedCanonicalValue === null
      ? 'unresolved'
      : formattedCanonicalValue === formattedExtractorValue
        ? 'confirmed'
        : 'different',
  }
}

function isProjectedAsCanonicalComparison(
  candidate: CurationCandidate,
  field: CurationDraftField,
): boolean {
  const canonicalPath = divergenceTargetPath(field)
  return canonicalPath !== null && candidate.draft.fields.some(
    (candidateField) => resolveEnvelopeFieldPath(candidateField) === canonicalPath,
  )
}

function hasUnresolvedValue(resolution: DomainEnvelopeReviewFieldResolution | null): boolean {
  return resolution?.values.some((value) => value.resolution_state === 'unresolved') ?? false
}

// A value's own leaf (its paper wording, status, lookup result or validator
// text) needs no column of its own when a grid cell of the same row already
// shows that value, with those details on its lines.
function isCoveredResolvableLeaf(row: HorizontalGridSourceRow, field: CurationDraftField): boolean {
  const resolution = row.resolutions.get(resolveEnvelopeFieldPath(field))
  if (!resolution?.leaf_key) {
    return false
  }
  const valuePaths = new Set(resolution.values.map((value) => value.value_path))
  return row.candidate.draft.fields.some((candidateField) => {
    const owner = row.resolutions.get(resolveEnvelopeFieldPath(candidateField))
    return Boolean(owner && !owner.leaf_key)
      && owner!.values.some((value) => valuePaths.has(value.value_path))
      && !isProjectedAsCanonicalComparison(row.candidate, candidateField)
      && isHorizontalGridDecisionField(row.reviewRow?.metadata ?? null, candidateField)
  })
}

function isGridCellField(row: HorizontalGridSourceRow, field: CurationDraftField): boolean {
  return !isProjectedAsCanonicalComparison(row.candidate, field)
    && isHorizontalGridDecisionField(row.reviewRow?.metadata ?? null, field)
}

// A column exists when some row needs it; a covered leaf alone adds none. A
// row whose leaf is covered still shows that leaf in a column other rows need.
function isGridColumnField(row: HorizontalGridSourceRow, field: CurationDraftField): boolean {
  return isGridCellField(row, field) && !isCoveredResolvableLeaf(row, field)
}

function resolutionLinesId(candidateId: string, columnKey: string): string {
  return `horizontal-grid-resolution-${encodeURIComponent(candidateId)}-${encodeURIComponent(columnKey)}`
}

// Each value's details go on the first cell that shows it; every cell
// showing the value is described by those lines.
function withResolutionDetails(
  candidateId: string,
  cells: HorizontalGridFieldCell[],
): HorizontalGridFieldCell[] {
  const ownerByValuePath = new Map<string, number>()
  cells.forEach((cell, index) => {
    if (!cell.resolution || cell.resolution.leaf_key) {
      return
    }
    for (const value of cell.resolution.values) {
      if (!ownerByValuePath.has(value.value_path)) {
        ownerByValuePath.set(value.value_path, index)
      }
    }
  })

  return cells.map((cell, index) => {
    const values = cell.resolution && !cell.resolution.leaf_key ? cell.resolution.values : []
    const resolutionDetails = values.filter(
      (value) => ownerByValuePath.get(value.value_path) === index,
    )
    const describedBy = [...new Set(values.map((value) => {
      const owner = ownerByValuePath.get(value.value_path)!
      return resolutionLinesId(candidateId, cells[owner]!.columnKey)
    }))]
    return {
      ...cell,
      resolutionDetails,
      resolutionLinesId: resolutionDetails.length > 0
        ? resolutionLinesId(candidateId, cell.columnKey)
        : null,
      resolutionDescribedBy: describedBy,
    }
  })
}

function fieldColumnKey(fieldPath: string): string {
  return `field:${encodeURIComponent(fieldPath)}`
}

function compareStrings(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0
}

function compareNullableStrings(left: string | null, right: string | null): number {
  if (left === right) {
    return 0
  }
  if (left === null) {
    return -1
  }
  if (right === null) {
    return 1
  }
  return compareStrings(left, right)
}

function adapterLayoutForField(
  candidate: CurationCandidate,
  fieldPath: string,
): CurationAdapterFieldLayoutEntry | null {
  const editorPack = getCurationAdapterEditorPack(candidate.adapter_key)
  return editorPack?.fieldLayout.find((entry) => entry.fieldPath === fieldPath) ?? null
}

function fieldOccurrence(
  row: HorizontalGridSourceRow,
  field: CurationDraftField,
): FieldOccurrence {
  const candidate = row.candidate
  const fieldPath = resolveEnvelopeFieldPath(field)
  const adapterLayout = adapterLayoutForField(candidate, fieldPath)

  return {
    row,
    candidate,
    field,
    fieldPath,
    label: adapterLayout?.label ?? field.label,
    order: adapterLayout?.order ?? field.order,
    groupKey: adapterLayout?.groupKey ?? field.group_key ?? null,
    groupLabel: adapterLayout?.groupLabel ?? field.group_label ?? null,
  }
}

function compareOccurrences(left: FieldOccurrence, right: FieldOccurrence): number {
  return (
    left.order - right.order
    || compareStrings(left.label, right.label)
    || left.candidate.order - right.candidate.order
    || compareStrings(left.candidate.candidate_id, right.candidate.candidate_id)
    || compareStrings(left.field.field_key, right.field.field_key)
  )
}

function isDescendantFieldPath(candidatePath: string, ancestorPath: string): boolean {
  return (
    candidatePath.startsWith(`${ancestorPath}.`)
    || candidatePath.startsWith(`${ancestorPath}[`)
  )
}

function summaryHasOpenFinding(
  summary: DomainEnvelopeValidationSummaryProjection,
): boolean {
  return (
    summary.open_finding_count > 0
    || summary.findings.some((finding) => finding.finding_status === 'open')
  )
}

function mostSpecificOwnedAncestorPath(
  projectionPath: string,
  candidateOwnerPaths: ReadonlySet<string>,
): string | null {
  let bestMatch: string | null = null
  for (const ownerPath of candidateOwnerPaths) {
    if (
      isDescendantFieldPath(projectionPath, ownerPath)
      && (bestMatch === null || ownerPath.length > bestMatch.length)
    ) {
      bestMatch = ownerPath
    }
  }
  return bestMatch
}

// Resolve which field column on this row owns a validation summary:
// - Exact match on a field present on this row always wins.
// - For open descendant findings without an exact present field on this row,
//   the deepest present ancestor column on this row owns it (avoiding routing
//   a row's finding onto another row's "Not available" child column).
// - Closed/resolved descendant summaries never attach to an ancestor column so
//   a single resolved child cannot falsely confirm the whole parent field.
// - Otherwise, exact match against any grid column preserves missing-field cell
//   validation when no present ancestor column exists on this row.
function ownerColumnPathForSummary(
  summary: DomainEnvelopeValidationSummaryProjection,
  rowPresentColumnPaths: ReadonlySet<string>,
  allVisibleColumnPaths: ReadonlySet<string>,
): string | null {
  const normalized = normalizeFieldPath(summary.field_path)
  if (normalized === null) {
    return null
  }
  if (rowPresentColumnPaths.has(normalized)) {
    return normalized
  }
  if (summaryHasOpenFinding(summary)) {
    const ancestor = mostSpecificOwnedAncestorPath(normalized, rowPresentColumnPaths)
    if (ancestor !== null) {
      return ancestor
    }
  }
  if (allVisibleColumnPaths.has(normalized)) {
    return normalized
  }
  return null
}

function rowHasOpenFindingOnFieldPath(
  row: HorizontalGridSourceRow,
  fieldPath: string,
  rowColumnPaths: ReadonlySet<string>,
): boolean {
  return row.validationSummaries.some((summary) => (
    summaryHasOpenFinding(summary)
    && ownerColumnPathForSummary(summary, rowColumnPaths, rowColumnPaths) === fieldPath
  ))
}

function occurrenceNeedsAttention(
  occurrence: FieldOccurrence,
  rowColumnPaths: ReadonlySet<string>,
): boolean {
  const { field, fieldPath, row } = occurrence
  if (field.stale_validation) {
    return true
  }

  const staleFieldKeys = row.candidate.validation?.stale_field_keys ?? []
  if (staleFieldKeys.includes(field.field_key) || staleFieldKeys.includes(fieldPath)) {
    return true
  }

  const validationResult = field.validation_result
  if (validationResult) {
    if (BLOCKING_FIELD_VALIDATION_STATUSES.has(validationResult.status)) {
      return true
    }
    if (
      !NON_BLOCKING_WARNING_STATUSES.has(validationResult.status)
      && validationResult.warnings.length > 0
    ) {
      return true
    }
  }

  const resolution = row.resolutions.get(fieldPath)
  if (resolution?.values.some((value) => value.override_disagreements.length > 0)) {
    return true
  }

  return rowHasOpenFindingOnFieldPath(row, fieldPath, rowColumnPaths)
}

function buildFieldColumns(
  rows: readonly HorizontalGridSourceRow[],
  workspaceLayout?: CurationWorkspaceLayout | null,
): HorizontalGridColumn[] {
  const occurrencesByPath = new Map<string, FieldOccurrence[]>()
  const rowColumnPathsByCandidateId = new Map<string, Set<string>>()

  for (const row of rows) {
    const rowColumnPaths = new Set<string>()
    rowColumnPathsByCandidateId.set(row.candidate.candidate_id, rowColumnPaths)
    for (const field of row.candidate.draft.fields) {
      // Divergence fields preserve what the extractor proposed before validation.
      // When the candidate also has the canonical target, the proposal belongs in
      // that target's Details comparison—not in a peer grid column that could be
      // mistaken for a second authoritative or curator-editable value.
      if (!isGridColumnField(row, field)) {
        continue
      }
      const occurrence = fieldOccurrence(row, field)
      rowColumnPaths.add(occurrence.fieldPath)
      const occurrences = occurrencesByPath.get(occurrence.fieldPath) ?? []
      occurrences.push(occurrence)
      occurrencesByPath.set(occurrence.fieldPath, occurrences)
    }
  }

  const defaultColumns = [...occurrencesByPath.entries()]
    .map(([fieldPath, occurrences]) => {
      const orderedOccurrences = [...occurrences].sort(compareOccurrences)
      const representative = orderedOccurrences[0]
      if (!representative) {
        throw new Error(`Horizontal grid field '${fieldPath}' has no field metadata`)
      }

      return {
        key: fieldColumnKey(fieldPath),
        kind: 'field' as const,
        fieldPath,
        label: representative.label,
        order: representative.order,
        required: occurrences.some(({ field }) => field.required),
        readOnly: occurrences.every(({ field }) => field.read_only),
        groupKey: representative.groupKey,
        groupLabel: representative.groupLabel,
      }
    })
    .sort((left, right) => left.order - right.order || compareStrings(left.fieldPath, right.fieldPath))

  if (!workspaceLayout) {
    return defaultColumns
  }

  const columnsByPath = new Map(
    defaultColumns.map((column) => [column.fieldPath, column]),
  )
  const chosenColumns: HorizontalGridColumn[] = []
  const chosenPaths = new Set<string>()

  for (const rawPath of workspaceLayout.columns) {
    const fieldPath = rawPath.trim()
    if (!fieldPath || chosenPaths.has(fieldPath)) {
      continue
    }
    const column = columnsByPath.get(fieldPath)
    if (!column) {
      continue
    }
    chosenPaths.add(fieldPath)
    chosenColumns.push(column)
  }

  const returningColumns: HorizontalGridColumn[] = []
  for (const column of defaultColumns) {
    if (chosenPaths.has(column.fieldPath)) {
      continue
    }
    const occurrences = occurrencesByPath.get(column.fieldPath) ?? []
    const needsAttention = occurrences.some((occurrence) => {
      const rowColumnPaths = rowColumnPathsByCandidateId.get(occurrence.candidate.candidate_id)
        ?? new Set<string>()
      return occurrenceNeedsAttention(occurrence, rowColumnPaths)
    })
    if (needsAttention) {
      returningColumns.push({
        ...column,
        needsAttention: true,
      })
    }
  }

  return [...chosenColumns, ...returningColumns]
}

function compareEvidence(
  left: DomainEnvelopeEvidenceAnchorProjection,
  right: DomainEnvelopeEvidenceAnchorProjection,
): number {
  return (
    compareNullableStrings(normalizeFieldPath(left.field_path), normalizeFieldPath(right.field_path))
    || compareStrings(left.anchor_id, right.anchor_id)
  )
}

function compareValidationSummaries(
  left: DomainEnvelopeValidationSummaryProjection,
  right: DomainEnvelopeValidationSummaryProjection,
): number {
  return (
    compareNullableStrings(normalizeFieldPath(left.field_path), normalizeFieldPath(right.field_path))
    || compareStrings(left.summary_id, right.summary_id)
  )
}

function validationProjection(
  summaries: readonly DomainEnvelopeValidationSummaryProjection[],
): HorizontalGridValidationProjection {
  const orderedSummaries = [...summaries].sort(compareValidationSummaries)

  return {
    summaries: orderedSummaries,
    statuses: orderedSummaries.map((summary) => summary.status),
    summaryCount: orderedSummaries.length,
    findingCount: orderedSummaries.reduce((count, summary) => count + summary.finding_count, 0),
    openFindingCount: orderedSummaries.reduce(
      (count, summary) => count + summary.open_finding_count,
      0,
    ),
  }
}

function normalizeFieldPath(fieldPath: string | null | undefined): string | null {
  return fieldPath?.trim() || null
}

function fieldPathMatches(projectionPath: string | null | undefined, fieldPath: string): boolean {
  return normalizeFieldPath(projectionPath) === fieldPath
}

function isObjectLevelProjection(projectionPath: string | null | undefined): boolean {
  return normalizeFieldPath(projectionPath) === null
}

function secondaryLabel(row: HorizontalGridSourceRow): string | null {
  return (
    row.reviewRow?.secondary_label?.trim()
    || row.candidate.secondary_label?.trim()
    || null
  )
}

function compareRows(
  left: HorizontalGridSourceRow,
  right: HorizontalGridSourceRow,
): number {
  return (
    left.candidate.order - right.candidate.order
    || compareStrings(left.candidate.candidate_id, right.candidate.candidate_id)
    || compareNullableStrings(
      left.projectionRef?.object_id ?? null,
      right.projectionRef?.object_id ?? null,
    )
  )
}

function fieldsByCanonicalPath(candidate: CurationCandidate): Map<string, CurationDraftField> {
  const fieldsByPath = new Map<string, CurationDraftField>()

  for (const field of candidate.draft.fields) {
    const fieldPath = resolveEnvelopeFieldPath(field)
    const existingField = fieldsByPath.get(fieldPath)
    if (existingField) {
      throw new Error(
        `Candidate '${candidate.candidate_id}' has multiple draft fields for canonical path `
        + `'${fieldPath}': '${existingField.field_key}' and '${field.field_key}'`,
      )
    }
    fieldsByPath.set(fieldPath, field)
  }

  return fieldsByPath
}

function reviewRowFields(reviewRow: DomainEnvelopeReviewRow): DomainEnvelopeReviewRowSummaryField[] {
  // The same field list the backend seeds draft fields from: the pack's
  // workspace fields when declared, otherwise its summary fields.
  if (!('workspace_fields' in reviewRow.metadata)) {
    return reviewRow.summary_fields
  }
  const workspaceFields = reviewRow.metadata.workspace_fields
  if (!Array.isArray(workspaceFields)) {
    throw new Error(
      `Review row '${reviewRow.object_id}' metadata.workspace_fields must be a list`,
    )
  }
  return workspaceFields as DomainEnvelopeReviewRowSummaryField[]
}

function resolutionsByFieldPath(
  reviewRow: DomainEnvelopeReviewRow | null,
): Map<string, DomainEnvelopeReviewFieldResolution> {
  const resolutions = new Map<string, DomainEnvelopeReviewFieldResolution>()
  for (const field of reviewRow ? reviewRowFields(reviewRow) : []) {
    if (field.resolution) {
      resolutions.set(field.field_path, field.resolution)
    }
  }
  return resolutions
}

function reviewFieldsMapByPath(
  reviewRow: DomainEnvelopeReviewRow | null,
): Map<string, DomainEnvelopeReviewRowSummaryField> {
  const fieldsByPath = new Map<string, DomainEnvelopeReviewRowSummaryField>()
  for (const field of reviewRow ? reviewRowFields(reviewRow) : []) {
    fieldsByPath.set(field.field_path, field)
  }
  return fieldsByPath
}

function trimmedStringOrNull(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null
}

export function isDirectListElementPath(valuePath: string, fieldPath: string): boolean {
  if (!fieldPath || !valuePath.startsWith(`${fieldPath}[`)) {
    return false
  }
  return /^\[\d+\]$/.test(valuePath.slice(fieldPath.length))
}

export function isResolutionValueScopedToField(
  value: DomainEnvelopeReviewResolvedValue,
  fieldPath: string,
  options?: { includeDescendants?: boolean },
): boolean {
  if (!fieldPath) {
    return false
  }
  if (value.value_path === fieldPath || isDirectListElementPath(value.value_path, fieldPath)) {
    return true
  }
  if (
    options?.includeDescendants
    && (value.value_path.startsWith(`${fieldPath}.`) || value.value_path.startsWith(`${fieldPath}[`))
  ) {
    return true
  }
  const prefix = value.value_path ? `${value.value_path}.` : ''
  if (value.id_key && fieldPath === `${prefix}${value.id_key}`) {
    return true
  }
  if (value.label_key && fieldPath === `${prefix}${value.label_key}`) {
    return true
  }
  return false
}

function isEmptyFieldValue(value: unknown): boolean {
  if (value === null || value === undefined || value === '') {
    return true
  }
  return Array.isArray(value) && value.length === 0
}

function cellDisplayPairs(
  field: CurationDraftField | null,
  fieldPath: string,
  resolution: DomainEnvelopeReviewFieldResolution | null,
  reviewField: DomainEnvelopeReviewRowSummaryField | null,
  hasReviewRow: boolean,
  displayText: string | null,
): HorizontalGridDisplayPair[] {
  if (!field || displayText === null || displayText === HORIZONTAL_GRID_UNRESOLVED_TEXT || isEmptyFieldValue(field.value)) {
    return []
  }

  // 1. Authoritative field-level pair from the ALL-1915 review projection
  //    (covers scalar identity leaves, species/taxon leaves, enum/group labels,
  //    and single-item lists without leaking parent identity onto sibling leaves).
  const reviewPrimary = trimmedStringOrNull(reviewField?.primary_label)
  if (reviewPrimary !== null) {
    return [
      {
        primaryLabel: reviewPrimary,
        identifierText: trimmedStringOrNull(reviewField?.identifier_text),
      },
    ]
  }

  // 2. Direct multi-value lists of resolvable items (e.g. evidence_code_curies,
  //    with_gene_identifiers, phenotype_terms) where every resolution value is
  //    a direct list element `${fieldPath}[<index>]`. Nested composite fields
  //    (e.g. condition_relations[0].condition_class) keep their composed displayText.
  if (
    Array.isArray(field.value)
    && resolution
    && !resolution.leaf_key
    && resolution.values.length === field.value.length
    && resolution.values.every((value) => isDirectListElementPath(value.value_path, fieldPath))
  ) {
    const resolvedWithPairs = resolution.values.some(
      (value) => value.resolution_state === 'resolved' && trimmedStringOrNull(value.primary_label) !== null,
    )
    if (resolvedWithPairs) {
      return resolution.values.map((value) => {
        const primary = value.resolution_state === 'resolved'
          ? trimmedStringOrNull(value.primary_label)
          : null
        if (primary !== null) {
          return {
            primaryLabel: primary,
            identifierText: trimmedStringOrNull(value.identifier_text),
          }
        }
        return {
          primaryLabel: trimmedStringOrNull(value.display_text) ?? HORIZONTAL_GRID_UNRESOLVED_TEXT,
          identifierText: null,
        }
      })
    }
  }

  // 3. Envelope-backed rows treat the current review projection as authoritative
  //    so edits or empty-list removals never resurrect stale draft metadata.
  if (hasReviewRow) {
    return []
  }

  // 4. Non-envelope drafts without a review row may still use static metadata pairs
  //    unless contradicted by a dirty edit.
  const metadataPrimary = trimmedStringOrNull(field.metadata?.primary_label)
  if (metadataPrimary !== null) {
    const metadataIdentifier = trimmedStringOrNull(field.metadata?.identifier_text)
    if (
      field.dirty
      && metadataIdentifier !== null
      && String(field.value).trim() !== metadataIdentifier
      && String(field.value).trim() !== metadataPrimary
    ) {
      return []
    }
    return [
      {
        primaryLabel: metadataPrimary,
        identifierText: metadataIdentifier,
      },
    ]
  }

  return []
}

function cellDisplayText(
  field: CurationDraftField | null,
  resolution: DomainEnvelopeReviewFieldResolution | null,
  comparison: HorizontalGridExtractorComparison | null,
): string | null {
  if (!field) {
    return null
  }
  // The review row is regenerated for the candidate's current revision, so
  // its reading already includes saved curator edits (e.g. an override).
  if (resolution) {
    return resolution.display_text || null
  }
  if (comparison?.outcome === 'unresolved') {
    return HORIZONTAL_GRID_UNRESOLVED_TEXT
  }
  return formatHorizontalGridValue(field.value, resolveValueLabelsFromMetadata(field.metadata))
}

function overriddenValues(
  resolution: DomainEnvelopeReviewFieldResolution | null,
): DomainEnvelopeReviewResolvedValue[] {
  if (!resolution || resolution.leaf_key) {
    return []
  }
  return resolution.values.filter((value) => value.curator_override)
}

const RESOLVABLE_METADATA_LEAF_KEYS = new Set([
  'mention',
  'resolution_state',
  'lookup_outcome',
  'validator_explanation',
  'validator_curator_message',
  'curator_override',
])

function isResolvableMetadataLeafSuffix(suffix: string): boolean {
  return (
    RESOLVABLE_METADATA_LEAF_KEYS.has(suffix)
    || suffix.startsWith('proposed_')
    || suffix.startsWith('overruled_')
  )
}

function isExplicitlyValidatableField(field: CurationDraftField): boolean {
  const metadata = field.metadata
  if (!metadata || typeof metadata !== 'object') {
    return false
  }
  if (metadata.validatable === true || typeof metadata.validator_binding_id === 'string') {
    return true
  }
  const nested = metadata.field_metadata
  if (nested && typeof nested === 'object' && !Array.isArray(nested)) {
    const nestedRecord = nested as Record<string, unknown>
    if (nestedRecord.validatable === true || typeof nestedRecord.validator_binding_id === 'string') {
      return true
    }
  }
  return false
}

function isHideWhenEmptyField(field: CurationDraftField): boolean {
  const metadata = field.metadata
  if (!metadata || typeof metadata !== 'object') {
    return false
  }
  if (metadata.hide_when_empty === true) {
    return true
  }
  const nested = metadata.field_metadata
  return Boolean(
    nested
    && typeof nested === 'object'
    && !Array.isArray(nested)
    && (nested as Record<string, unknown>).hide_when_empty === true,
  )
}

function indexIdentityFieldPathsByValuePath(
  resolutions: ReadonlyMap<string, DomainEnvelopeReviewFieldResolution>,
): Map<string, Set<string>> {
  const index = new Map<string, Set<string>>()
  for (const resolution of resolutions.values()) {
    for (const value of resolution.values) {
      if (typeof value.value_path !== 'string') {
        continue
      }
      let paths = index.get(value.value_path)
      if (!paths) {
        paths = new Set<string>()
        index.set(value.value_path, paths)
      }
      for (const identityPath of value.identity_field_paths) {
        paths.add(identityPath)
      }
    }
  }
  return index
}

function readCvPickerPaths(raw: unknown, { allowEmptyRoot = false }: { allowEmptyRoot?: boolean } = {}): string[] {
  if (!Array.isArray(raw)) {
    return []
  }
  const unique = new Set<string>()
  for (const item of raw) {
    if (typeof item === 'string') {
      const trimmed = item.trim()
      if (trimmed.length > 0 || (allowEmptyRoot && item === '')) {
        unique.add(trimmed)
      }
    }
  }
  return [...unique]
}

function cvPickerPathsForCell(
  fieldPath: string,
  field: CurationDraftField,
  rowCvPickerPaths: readonly string[],
  identityPathsByValuePath: ReadonlyMap<string, ReadonlySet<string>>,
  isLeafMetadataField: boolean,
): string[] {
  if (isLeafMetadataField || rowCvPickerPaths.length === 0) {
    return []
  }
  const matches: string[] = []
  for (const pickerPath of rowCvPickerPaths) {
    if (pickerPath === '') {
      const rootIdentityPaths = identityPathsByValuePath.get('')
      if (rootIdentityPaths?.has(fieldPath)) {
        matches.push(pickerPath)
      }
      continue
    }
    if (
      fieldPath === pickerPath
      || pickerPath.startsWith(`${fieldPath}[`)
      || pickerPath.startsWith(`${fieldPath}.`)
    ) {
      matches.push(pickerPath)
      continue
    }
    if (fieldPath.startsWith(`${pickerPath}.`)) {
      const suffix = fieldPath.slice(pickerPath.length + 1)
      if (suffix.includes('.') || suffix.includes('[')) {
        continue
      }
      const knownIdentityPaths = identityPathsByValuePath.get(pickerPath)
      if (knownIdentityPaths) {
        if (knownIdentityPaths.has(fieldPath)) {
          matches.push(pickerPath)
        }
        continue
      }
      // Empty optional CV object with no reading yet: never unlock resolvable
      // metadata leaves (mention/status/etc.); only match an editable or
      // explicitly validator-bound identity leaf (e.g. data_provider.abbreviation).
      if (
        !isResolvableMetadataLeafSuffix(suffix)
        && (!field.read_only || isExplicitlyValidatableField(field))
      ) {
        matches.push(pickerPath)
      }
    }
  }
  return matches
}

// A curator overrides one value, the object itself included, from a cell that
// is that value, one of its identity keys, or a list or record holding it at
// any depth (a list element, or e.g. one component of a condition). The
// backend says which values take an override (overridable: an open value
// field and editable identity fields). For mixed composite containers whose
// wrapper field lacks editable: true (e.g. condition_relations), independently
// overridable, non-container-protected descendants remain editable.
function overrideTargets(
  fieldPath: string,
  resolution: DomainEnvelopeReviewFieldResolution | null,
  isLeafMetadataField: boolean,
  fieldReadOnly: boolean,
): DomainEnvelopeReviewResolvedValue[] {
  if (isLeafMetadataField || !resolution || resolution.leaf_key) {
    return []
  }
  return resolution.values.filter((value) => {
    if (!value.overridable || value.issue || !(value.id_key || value.label_key)) {
      return false
    }
    const isDirectTarget = fieldPath === value.value_path || value.identity_field_paths.includes(fieldPath)
    if (isDirectTarget) {
      return !fieldReadOnly
    }
    const isDescendantTarget =
      value.value_path.startsWith(`${fieldPath}[`) || value.value_path.startsWith(`${fieldPath}.`)
    return isDescendantTarget && !value.container_protected
  })
}

function rationaleForCandidate(candidate: CurationCandidate): HorizontalGridRowContext['rationale'] {
  const field = candidate.draft.fields.find(
    (item) => resolveEnvelopeFieldPath(item) === HORIZONTAL_GRID_RATIONALE_FIELD_PATH,
  )
  if (!field) {
    return null
  }
  return {
    value: typeof field.value === 'string' && field.value.trim() ? field.value.trim() : null,
  }
}

function contextForRow(row: HorizontalGridSourceRow): HorizontalGridRowContext {
  const candidate = row.candidate

  return {
    candidateId: candidate.candidate_id,
    objectId: row.projectionRef?.object_id ?? null,
    envelopeId: row.projectionRef?.envelope_id ?? null,
    envelopeRevision: row.projectionRef?.envelope_revision ?? null,
    objectType: row.reviewRow?.object_type ?? null,
    objectRole: row.reviewRow?.object_role ?? null,
    identityLabel: objectSelectorLabel(row),
    secondaryLabel: secondaryLabel(row),
    candidateStatus: candidate.status,
    candidateSource: candidate.source,
    candidateMetadata: candidate.metadata,
    summaryFields: row.reviewRow ? [...row.reviewRow.summary_fields] : null,
    reviewRowMetadata: row.reviewRow?.metadata ?? null,
    rationale: rationaleForCandidate(candidate),
  }
}

function projectRow(
  row: HorizontalGridSourceRow,
  fieldColumns: readonly HorizontalGridColumn[],
): HorizontalGridRow {
  const fieldsByPath = fieldsByCanonicalPath(row.candidate)
  const projectedFieldsByPath = new Map(
    [...fieldsByPath.entries()].filter(([, field]) => isGridCellField(row, field)),
  )
  const evidence = [...row.evidenceAnchors].sort(compareEvidence)
  const validationSummaries = [...row.validationSummaries].sort(compareValidationSummaries)
  const columnFieldPaths = new Set(
    fieldColumns.flatMap((column) => column.fieldPath === null ? [] : [column.fieldPath]),
  )
  const rowPresentColumnPaths = new Set(
    fieldColumns.flatMap((column) => (
      column.fieldPath !== null && projectedFieldsByPath.has(column.fieldPath)
        ? [column.fieldPath]
        : []
    )),
  )
  const summaryOwnerBySummary = new Map(
    validationSummaries.map((projection) => [
      projection,
      ownerColumnPathForSummary(projection, rowPresentColumnPaths, columnFieldPaths),
    ]),
  )
  const context = contextForRow(row)
  const objectValidation = validationSummaries.filter((projection) =>
    isObjectLevelProjection(projection.field_path),
  )
  // Keep evidence reachable without pretending that it supports a different field.
  // Object-level projections and projections without an actionable field cell belong
  // on the row context control, while exact field matches stay on their field cells.
  const contextEvidence = evidence.filter((projection) => (
    isObjectLevelProjection(projection.field_path)
    || !fieldColumns.some((column) => (
      column.fieldPath !== null
      && projectedFieldsByPath.has(column.fieldPath)
      && fieldPathMatches(projection.field_path, column.fieldPath)
    ))
  ))

  const rowCvPickerPaths = readCvPickerPaths(row.reviewRow?.metadata?.cv_picker_paths)
  const rowTypeaheadPickerPaths = readCvPickerPaths(
    row.reviewRow?.metadata?.typeahead_picker_paths,
    { allowEmptyRoot: true },
  )
  const identityPathsByValuePath = indexIdentityFieldPathsByValuePath(row.resolutions)

  const cells = fieldColumns.map((column): HorizontalGridFieldCell => {
    const fieldPath = column.fieldPath
    if (fieldPath === null) {
      throw new Error(`Horizontal grid field column '${column.key}' has no canonical path`)
    }

    const field = projectedFieldsByPath.get(fieldPath) ?? null
    const cellEvidence = evidence.filter((projection) =>
      fieldPathMatches(projection.field_path, fieldPath),
    )
    const cellValidation = validationSummaries.filter((projection) =>
      summaryOwnerBySummary.get(projection) === fieldPath,
    )
    const ownedOpenDescendantFinding = cellValidation.some((projection) => (
      !fieldPathMatches(projection.field_path, fieldPath)
      && summaryHasOpenFinding(projection)
    ))

    const baseState = field ? fieldState(field, cellValidation) : null
    const resolution = field ? row.resolutions.get(fieldPath) ?? null : null
    const canonicalUnresolved = Boolean(field && !resolution?.leaf_key)
      && hasUnresolvedValue(resolution)
    const overridden = field ? overriddenValues(resolution) : []
    // A value's own leaves (paper wording, status, lookup result, validator
    // text) are set by extraction and validation; curators edit a value's
    // identity through a server-declared CV picker or a curator override.
    const isLeafMetadataField = Boolean(resolution?.leaf_key)
    const fieldReadOnly = Boolean(field?.read_only)
    const baseReadOnly = fieldReadOnly || isLeafMetadataField
    const cvPaths = field
      ? cvPickerPathsForCell(
        fieldPath,
        field,
        rowCvPickerPaths,
        identityPathsByValuePath,
        isLeafMetadataField,
      )
      : []
    const cvPathSet = new Set(cvPaths)
    const typeaheadPaths = field
      ? cvPickerPathsForCell(
        fieldPath,
        field,
        rowTypeaheadPickerPaths,
        identityPathsByValuePath,
        isLeafMetadataField,
      ).filter((path) => !cvPathSet.has(path))
      : []
    const pickerPathSet = new Set([...cvPaths, ...typeaheadPaths])
    const targets = field
      ? overrideTargets(fieldPath, resolution, isLeafMetadataField, fieldReadOnly).filter(
        (value) => !pickerPathSet.has(value.value_path),
      )
      : []
    const reviewField = field ? row.reviewFieldsByPath.get(fieldPath) ?? null : null
    const emptiedOmittedCollection = Boolean(
      field
      && row.reviewRow !== null
      && reviewField === null
      && Array.isArray(field.value)
      && field.value.length === 0
      && isHideWhenEmptyField(field),
    )
    // Server-declared CV / typeahead picker paths and independently overridable composite
    // descendants remain editable even when the wrapper field is read-only.
    // Emptied hide_when_empty collection fields omitted by the review projection
    // stay read-only until a supported target exists.
    const cellReadOnly = cvPaths.length > 0 || typeaheadPaths.length > 0 || targets.length > 0
      ? false
      : baseReadOnly || emptiedOmittedCollection || Boolean(resolution?.values.length)
    const overrideDisagreements = overridden.flatMap((value) => value.override_disagreements)
    const projectedComparison = field
      ? extractorComparison(row.candidate, field, fieldPath, canonicalUnresolved)
      : null
    const validatorResolved = !field?.stale_validation
      && !ownedOpenDescendantFinding
      && cellValidation.some((summary) => summary.status === 'resolved')
      && cellValidation.every((summary) => (
        summary.status === 'resolved' || summary.status === 'waived'
      ))
    // A populated canonical-shaped field is not proof that validation ran. Only a
    // resolved validation projection may describe the second stage as a validator
    // result; otherwise the extractor value remains explicitly unvalidated.
    const comparison = projectedComparison
      ? overridden.length > 0 && !canonicalUnresolved
        ? { ...projectedComparison, outcome: 'overridden' as const }
        : projectedComparison.outcome === 'unresolved'
        ? projectedComparison
        : validatorResolved
          ? projectedComparison
          : baseState === 'resolved'
            ? { ...projectedComparison, outcome: 'overridden' as const }
            : { ...projectedComparison, outcome: 'unresolved' as const }
      : null
    const comparedState = field
      ? comparison?.outcome === 'different'
        ? 'needs-review'
        : comparison?.outcome === 'unresolved'
          ? baseState === 'needs-review' ? 'needs-review' : 'ai-unconfirmed'
          : baseState
      : null
    // A value that reads unresolved is never presented as validated. An owned
    // open descendant finding takes precedence over a curator override on
    // another child in the same parent/list cell so the cell stays needs-review.
    const projectedState = field && ownedOpenDescendantFinding
      ? 'needs-review'
      : field && overridden.length > 0 && !canonicalUnresolved
        ? overrideDisagreements.length > 0 ? 'needs-review' : 'resolved'
        : canonicalUnresolved && comparedState === 'resolved'
          ? 'needs-review'
          : comparedState

    const computedDisplayText = cellDisplayText(field, resolution, comparison)

    return {
      columnKey: column.key,
      fieldKey: field?.field_key ?? null,
      fieldPath,
      hasField: field !== null,
      value: field?.value ?? null,
      displayText: computedDisplayText,
      displayPairs: cellDisplayPairs(
        field,
        fieldPath,
        resolution,
        reviewField,
        row.reviewRow !== null,
        computedDisplayText,
      ),
      resolution,
      resolutionDetails: [],
      resolutionLinesId: null,
      resolutionDescribedBy: [],
      curatorOverride: overridden.length > 0,
      overrideDisagreements,
      overrideTargets: targets,
      cvPickerPaths: cvPaths,
      typeaheadPickerPaths: typeaheadPaths,
      required: field?.required ?? null,
      readOnly: field ? cellReadOnly : null,
      staleValidation: field?.stale_validation ?? null,
      state: projectedState,
      fieldValidation: field?.validation_result ?? null,
      evidence: cellEvidence,
      validation: validationProjection(cellValidation),
      extractorComparison: comparison,
    }
  })

  return {
    candidateId: row.candidate.candidate_id,
    contextCell: {
      columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
      value: context,
      evidence: contextEvidence,
      validation: validationProjection(objectValidation),
    },
    cells: withResolutionDetails(row.candidate.candidate_id, cells),
    evidence,
    validation: validationProjection(validationSummaries),
    unmappedEvidence: evidence.filter((projection) => {
      const fieldPath = normalizeFieldPath(projection.field_path)
      return fieldPath !== null && !columnFieldPaths.has(fieldPath)
    }),
    unmappedValidation: validationProjection(validationSummaries.filter((projection) => (
      normalizeFieldPath(projection.field_path) !== null
      && summaryOwnerBySummary.get(projection) === null
    ))),
  }
}

function sameProjectionRef(
  left: DomainEnvelopeProjectionRef,
  right: DomainEnvelopeProjectionRef,
): boolean {
  return (
    left.envelope_id === right.envelope_id
    && left.object_id === right.object_id
    && left.envelope_revision === right.envelope_revision
  )
}

function sourceRows({
  candidates,
  envelopeReviewRows,
}: BuildHorizontalGridModelInput): HorizontalGridSourceRow[] {
  const candidateIds = new Set(candidates.map((candidate) => candidate.candidate_id))
  const reviewRowsByCandidateId = new Map<string, WorkspaceEnvelopeObjectReviewRow>()

  for (const reviewRow of envelopeReviewRows) {
    const candidateId = reviewRow.candidate.candidate_id
    if (!candidateIds.has(candidateId)) {
      throw new Error(
        `Envelope review row references candidate '${candidateId}' outside the current candidates`,
      )
    }
    if (reviewRowsByCandidateId.has(candidateId)) {
      throw new Error(`Candidate '${candidateId}' has multiple envelope review rows`)
    }
    reviewRowsByCandidateId.set(candidateId, reviewRow)
  }

  return candidates.map((candidate) => {
    const envelopeReviewRow = reviewRowsByCandidateId.get(candidate.candidate_id) ?? null
    if (candidate.projection_ref) {
      if (!envelopeReviewRow) {
        throw new Error(
          `Candidate '${candidate.candidate_id}' has an envelope projection but no envelope review row`,
        )
      }
      if (!sameProjectionRef(candidate.projection_ref, envelopeReviewRow.projectionRef)) {
        throw new Error(
          `Envelope review row projection does not match candidate '${candidate.candidate_id}'`,
        )
      }
      if (!envelopeReviewRow.reviewRow) {
        throw new Error(
          `Candidate '${candidate.candidate_id}' has an unresolved envelope review row`,
        )
      }

      return {
        candidate,
        projectionRef: candidate.projection_ref,
        reviewRow: envelopeReviewRow.reviewRow,
        resolutions: resolutionsByFieldPath(envelopeReviewRow.reviewRow),
        reviewFieldsByPath: reviewFieldsMapByPath(envelopeReviewRow.reviewRow),
        evidenceAnchors: envelopeReviewRow.evidenceAnchors,
        validationSummaries: envelopeReviewRow.validationSummaries,
      }
    }

    if (envelopeReviewRow) {
      throw new Error(
        `Envelope review row references candidate '${candidate.candidate_id}' without an envelope projection`,
      )
    }

    return {
      candidate,
      projectionRef: null,
      reviewRow: null,
      resolutions: new Map(),
      reviewFieldsByPath: new Map(),
      evidenceAnchors: candidate.evidence_anchor_projections ?? [],
      validationSummaries: candidate.validation_summary_projections ?? [],
    }
  })
}

export function buildHorizontalGridModel(
  input: BuildHorizontalGridModelInput,
): HorizontalGridModel {
  const orderedRows = sourceRows(input).sort(compareRows)
  const fieldColumns = buildFieldColumns(orderedRows, input.workspaceLayout ?? null)

  return {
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
      ...fieldColumns,
    ],
    rows: orderedRows.map((row) => projectRow(row, fieldColumns)),
  }
}
