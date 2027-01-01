import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import MoreHorizRoundedIcon from '@mui/icons-material/MoreHorizRounded'
import { Divider, IconButton, Menu, MenuItem, Stack, Tooltip } from '@mui/material'
import { alpha } from '@mui/material/styles'

import {
  getCurationAdapterEditorPack,
} from '@/features/curation/adapters'
import {
  buildNavigationCommandFromEnvelopeEvidenceProjection,
  dispatchEvidenceNavigationCommand,
} from '@/features/curation/evidence'
import RejectReasonDialog from '@/features/curation/editor/RejectReasonDialog'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import type {
  CurationCandidate,
  CurationDraftField,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeReviewResolvedValue,
  DomainEnvelopeValidationFindingProjection,
  RetirableRecord,
} from '@/features/curation/types'
import {
  useCurationWorkspaceAutosave,
  useCurationWorkspaceContext,
} from '@/features/curation/workspace/CurationWorkspaceContext'
import {
  resolveEnvelopeFieldPath,
} from '@/features/curation/workspace/workspaceState'
import HorizontalCurationGrid, {
  type HorizontalCurationGridProps,
  type HorizontalGridContextRenderArgs,
  type HorizontalGridFieldRenderArgs,
} from './HorizontalCurationGrid'
import HorizontalGridCellActions from './HorizontalGridCellActions'
import {
  HorizontalGridContextCellContent,
  HorizontalGridFieldCellContent,
  contextEvidenceFieldPath,
  contextEvidenceLabel,
} from './HorizontalGridCells'
import HorizontalGridEvidencePopover, {
  type HorizontalGridEvidencePopoverTarget,
  type InspectorFieldOption,
  type InspectorTabKey,
} from './HorizontalGridEvidencePopover'
import HorizontalGridFieldEditorDialog from './HorizontalGridFieldEditorDialog'
import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import {
  applyColumnSortAndFilters,
  pruneColumnFilters,
  pruneColumnSortState,
  type ColumnFiltersState,
  type ColumnSortState,
} from './gridColumnFilterSort'
import CVOptionPickerDialog from './CVOptionPickerDialog'
import TypeaheadOptionPickerDialog from './TypeaheadOptionPickerDialog'
import HorizontalGridOverrideEditorDialog from './HorizontalGridOverrideEditorDialog'
import RemoveRecordDialog from './RemoveRecordDialog'
import { HORIZONTAL_GRID_UNRESOLVED_TEXT } from './horizontalGridFormatting'
import type { HorizontalGridRow } from './horizontalGridModel'
import {
  horizontalGridOverridePatch,
  horizontalGridRemoveElementPatch,
  horizontalGridRemoveOverridePatch,
  type HorizontalGridOverridePatch,
} from './horizontalGridOverride'
import { collectRowCandidateMatches } from './candidateMatches'

interface EditingTarget {
  candidateId: string
  fieldKey: string
  fieldPath: string
}

interface OverrideTarget {
  candidateId: string
  // The cell the editor was opened from; its override targets come from the
  // current model, so a refresh after a rejection updates their stored state.
  fieldPath: string
  fieldLabel: string
  // Distinguishes each opening, so the editor starts from stored values again.
  openedAt: number
}

interface CvPickerTarget {
  candidateId: string
  fieldPath: string
  fieldLabel: string
  initialPickerPath: string | null
  openedAt: number
}

const RECORD_INSPECTOR_CHIP_KEY = '__record__'

interface InspectorState {
  candidateId: string
  mode: 'record' | 'field' | 'context'
  fieldPath: string | null
  contextProjection?: DomainEnvelopeEvidenceAnchorProjection
  anchorEl?: HTMLElement | null
  initialTab?: InspectorTabKey
  tabRequestId: number
}

export type InteractiveHorizontalCurationGridProps = Omit<
  HorizontalCurationGridProps,
  'renderCellActions' | 'renderContextCell' | 'renderFieldCell' | 'renderRowActions' | 'onSelectCandidate'
> & {
  onReviewChanged?: () => void | Promise<void>
  canAcceptCandidate?: (candidateId: string) => boolean
  decisionPending?: boolean
  onAcceptCandidate?: (candidateId: string) => boolean | void | Promise<boolean | void>
  onRejectCandidate?: (candidateId: string, reason?: string | null) => boolean | void | Promise<boolean | void>
  onEnsurePdfVisible?: () => void
  toggleInspectorSignal?: number
  rejectRequest?: { candidateId: string; nonce: number } | null
}

function candidateForRow(
  candidates: readonly CurationCandidate[],
  candidateId: string,
): CurationCandidate {
  const candidate = candidates.find((item) => item.candidate_id === candidateId)
  if (!candidate) {
    throw new Error(`Horizontal grid row references missing candidate '${candidateId}'`)
  }
  return candidate
}

function canonicalFieldForCell(
  candidates: readonly CurationCandidate[],
  { cell, row }: HorizontalGridFieldRenderArgs,
): { candidate: CurationCandidate; field: CurationDraftField | null } {
  const candidate = candidateForRow(candidates, row.candidateId)
  if (!cell.hasField) {
    return { candidate, field: null }
  }

  if (!cell.fieldKey) {
    throw new Error(`Horizontal grid field '${cell.fieldPath}' has no canonical field key`)
  }

  const field = candidate.draft.fields.find((item) => item.field_key === cell.fieldKey)
  if (!field) {
    throw new Error(
      `Horizontal grid field '${cell.fieldPath}' is missing candidate field '${cell.fieldKey}'`,
    )
  }

  const canonicalPath = resolveEnvelopeFieldPath(field)
  if (canonicalPath !== cell.fieldPath) {
    throw new Error(
      `Horizontal grid field '${cell.fieldPath}' does not match canonical path '${canonicalPath}'`,
    )
  }

  return { candidate, field }
}

interface RowMenuTarget {
  anchorEl: HTMLElement
  row: HorizontalGridRow
  retirableRecord: RetirableRecord | null
}

interface RemoveRecordTarget {
  label: string
  record: RetirableRecord
}

function retirableRecordKey(envelopeId: string, objectId: string): string {
  return JSON.stringify([envelopeId, objectId])
}

function firstNavigableProjectionForRow(
  row: HorizontalGridRow,
): { projection: DomainEnvelopeEvidenceAnchorProjection; fieldPath: string | null } | null {
  for (const cell of row.cells) {
    for (const projection of cell.evidence) {
      if (buildNavigationCommandFromEnvelopeEvidenceProjection(projection)) {
        return { projection, fieldPath: cell.fieldPath }
      }
    }
  }
  for (const projection of row.contextCell.evidence) {
    if (buildNavigationCommandFromEnvelopeEvidenceProjection(projection)) {
      return { projection, fieldPath: contextEvidenceFieldPath(projection) }
    }
  }
  return null
}

interface RecordEvidenceGroup {
  key: string
  representative: DomainEnvelopeEvidenceAnchorProjection
  projections: DomainEnvelopeEvidenceAnchorProjection[]
}

function groupedEvidenceForRow(row: HorizontalGridRow): RecordEvidenceGroup[] {
  const seenAnchors = new Set<string>()
  const groupsByKey = new Map<string, RecordEvidenceGroup>()
  const groups: RecordEvidenceGroup[] = []

  const append = (projections: readonly DomainEnvelopeEvidenceAnchorProjection[]) => {
    for (const projection of projections) {
      if (seenAnchors.has(projection.anchor_id)) {
        continue
      }
      seenAnchors.add(projection.anchor_id)
      const recordId = projection.evidence_record_id?.trim()
      const groupKey = recordId ? `record:${recordId}` : `anchor:${projection.anchor_id}`
      const existing = groupsByKey.get(groupKey)
      if (existing) {
        existing.projections.push(projection)
        if (
          !buildNavigationCommandFromEnvelopeEvidenceProjection(existing.representative)
          && buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
        ) {
          existing.representative = projection
        }
      } else {
        const group: RecordEvidenceGroup = {
          key: groupKey,
          representative: projection,
          projections: [projection],
        }
        groupsByKey.set(groupKey, group)
        groups.push(group)
      }
    }
  }

  append(row.evidence)
  append(row.contextCell.evidence)
  for (const cell of row.cells) {
    append(cell.evidence)
  }
  return groups
}

function findingAllowsCuratorOverride(
  finding: DomainEnvelopeValidationFindingProjection,
): boolean {
  const validationMetadata = finding.details.validation_metadata
  if (
    validationMetadata === null
    || typeof validationMetadata !== 'object'
    || Array.isArray(validationMetadata)
  ) {
    return false
  }
  const curatorOverride = (validationMetadata as Record<string, unknown>).curator_override
  return (
    curatorOverride !== null
    && typeof curatorOverride === 'object'
    && !Array.isArray(curatorOverride)
    && (curatorOverride as Record<string, unknown>).allowed === true
  )
}

function envelopeFindingRequiresAttention(
  finding: DomainEnvelopeValidationFindingProjection,
): boolean {
  return finding.finding_status === 'open'
    || (
      finding.finding_status === 'waived'
      && !findingAllowsCuratorOverride(finding)
    )
}

function candidateHasBlockingValidation(
  candidate: CurationCandidate | null,
): boolean {
  if (!candidate) {
    return false
  }
  const validation = candidate.validation
  if (validation) {
    const blocking =
      validation.counts.ambiguous
      + validation.counts.not_found
      + validation.counts.invalid_format
      + validation.counts.conflict
      + validation.counts.unresolved
    if (blocking > 0 || validation.stale_field_keys.length > 0) {
      return true
    }
  }
  return (candidate.validation_summary_projections ?? []).some(
    (summary) => summary.open_finding_count > 0,
  )
}

function recordStateForRow(
  row: HorizontalGridRow,
  candidate: CurationCandidate | null,
): FieldStateKind | null {
  const presentCells = row.cells.filter((cell) => cell.hasField)
  const summaries = row.validation.summaries

  if (
    presentCells.some((cell) => (
      cell.state === 'needs-review'
      || Boolean(cell.staleValidation)
      || cell.extractorComparison?.outcome === 'unresolved'
      || cell.overrideDisagreements.length > 0
      || (cell.resolution?.values.some((value) => value.resolution_state === 'unresolved') ?? false)
    ))
    || row.validation.openFindingCount > 0
    || summaries.some((summary) => (
      summary.status === 'unresolved'
      || summary.status === 'blocked'
      || summary.findings.some(envelopeFindingRequiresAttention)
    ))
    || candidateHasBlockingValidation(candidate)
  ) {
    return 'needs-review'
  }

  if (presentCells.length === 0 && summaries.length === 0) {
    return null
  }

  if (
    presentCells.some((cell) => cell.state === 'ai-unconfirmed')
    || summaries.some((summary) => summary.status !== 'resolved' && summary.status !== 'waived')
  ) {
    return 'ai-unconfirmed'
  }

  if (
    summaries.length > 0
    || (presentCells.length > 0 && presentCells.every((cell) => cell.state === 'resolved'))
  ) {
    return 'resolved'
  }

  return 'ai-unconfirmed'
}

export default function InteractiveHorizontalCurationGrid({
  model,
  onReviewChanged,
  canAcceptCandidate,
  decisionPending = false,
  onAcceptCandidate,
  onRejectCandidate,
  onEnsurePdfVisible,
  toggleInspectorSignal = 0,
  rejectRequest = null,
  sortState: controlledSortState,
  onSortStateChange,
  columnFilters: controlledColumnFilters,
  onColumnFiltersChange,
  ...gridProps
}: InteractiveHorizontalCurationGridProps) {
  const {
    activeCandidateId,
    candidates,
    session,
    setActiveCandidate,
    workspace,
  } = useCurationWorkspaceContext()
  const autosave = useCurationWorkspaceAutosave()
  const [internalSortState, setInternalSortState] = useState<ColumnSortState | null>(null)
  const [internalColumnFilters, setInternalColumnFilters] = useState<ColumnFiltersState>({})
  const sortState = controlledSortState !== undefined ? controlledSortState : internalSortState
  const columnFilters = controlledColumnFilters !== undefined ? controlledColumnFilters : internalColumnFilters
  const handleSortStateChange = onSortStateChange ?? setInternalSortState
  const handleColumnFiltersChange = onColumnFiltersChange ?? setInternalColumnFilters

  const validColumnKeys = useMemo(
    () => new Set(model.columns.map((column) => column.key)),
    [model.columns],
  )
  const visibleRows = useMemo(
    () => applyColumnSortAndFilters(
      model.rows,
      pruneColumnSortState(sortState, validColumnKeys),
      pruneColumnFilters(columnFilters, validColumnKeys),
    ),
    [columnFilters, model.rows, sortState, validColumnKeys],
  )
  const [editingTarget, setEditingTarget] = useState<EditingTarget | null>(null)
  const [overrideTarget, setOverrideTarget] = useState<OverrideTarget | null>(null)
  const [overrideError, setOverrideError] = useState<string | null>(null)
  const [overrideSaving, setOverrideSaving] = useState(false)
  const [cvPickerTarget, setCvPickerTarget] = useState<CvPickerTarget | null>(null)
  const [cvPickerError, setCvPickerError] = useState<string | null>(null)
  const [cvPickerSaving, setCvPickerSaving] = useState(false)
  const cvPickerTargetRef = useRef<CvPickerTarget | null>(null)
  cvPickerTargetRef.current = cvPickerTarget
  const [typeaheadPickerTarget, setTypeaheadPickerTarget] = useState<CvPickerTarget | null>(null)
  const [typeaheadPickerError, setTypeaheadPickerError] = useState<string | null>(null)
  const [typeaheadPickerSaving, setTypeaheadPickerSaving] = useState(false)
  const typeaheadPickerTargetRef = useRef<CvPickerTarget | null>(null)
  typeaheadPickerTargetRef.current = typeaheadPickerTarget
  const typeaheadSaveSeqRef = useRef(0)
  const [inspectorState, setInspectorState] = useState<InspectorState | null>(null)
  const [rowMenuTarget, setRowMenuTarget] = useState<RowMenuTarget | null>(null)
  const [removeTarget, setRemoveTarget] = useState<RemoveRecordTarget | null>(null)
  const [rejectTargetCandidateId, setRejectTargetCandidateId] = useState<string | null>(null)
  const [rejectReason, setRejectReason] = useState('')
  const [rejectError, setRejectError] = useState<string | null>(null)
  const [rejectSubmitting, setRejectSubmitting] = useState(false)

  const lastToggleSignalRef = useRef(toggleInspectorSignal)
  const lastRejectNonceRef = useRef<number | null>(rejectRequest?.nonce ?? null)
  const prevActiveCandidateIdRef = useRef<string | null>(activeCandidateId)
  const tabRequestSeqRef = useRef(0)

  const nextTabRequestId = useCallback(() => {
    tabRequestSeqRef.current += 1
    return tabRequestSeqRef.current
  }, [])

  const retirableByKey = useMemo(() => {
    const index = new Map<string, RetirableRecord>()
    for (const record of workspace.retirable_records ?? []) {
      index.set(retirableRecordKey(record.envelope_id, record.object_id), record)
    }
    return index
  }, [workspace.retirable_records])

  const activeRemoveRecord = removeTarget
    ? retirableByKey.get(
        retirableRecordKey(
          removeTarget.record.envelope_id,
          removeTarget.record.object_id,
        ),
      ) ?? null
    : null

  useEffect(() => {
    if (removeTarget && !activeRemoveRecord) {
      setRemoveTarget(null)
    }
  }, [activeRemoveRecord, removeTarget])

  // Respond to parent `e` keyboard shortcut to toggle the Slide-Over Inspector Drawer.
  useEffect(() => {
    if (toggleInspectorSignal === lastToggleSignalRef.current) {
      return
    }
    lastToggleSignalRef.current = toggleInspectorSignal
    if (inspectorState) {
      setInspectorState(null)
      return
    }
    const row = visibleRows.find((item) => item.candidateId === activeCandidateId) ?? visibleRows[0]
    if (!row) {
      return
    }
    if (row.candidateId !== activeCandidateId) {
      setActiveCandidate(row.candidateId)
    }
    setInspectorState({
      candidateId: row.candidateId,
      mode: 'record',
      fieldPath: null,
      initialTab: 'evidence',
      tabRequestId: nextTabRequestId(),
    })
  }, [activeCandidateId, inspectorState, nextTabRequestId, setActiveCandidate, toggleInspectorSignal, visibleRows])

  // Respond to parent `r` keyboard shortcut to open RejectReasonDialog for active candidate.
  useEffect(() => {
    if (!rejectRequest || rejectRequest.nonce === lastRejectNonceRef.current) {
      return
    }
    lastRejectNonceRef.current = rejectRequest.nonce
    setRejectReason('')
    setRejectError(null)
    setRejectTargetCandidateId(rejectRequest.candidateId)
  }, [rejectRequest])

  // Close RejectReasonDialog if the targeted candidate disappears from workspace candidates.
  useEffect(() => {
    if (
      rejectTargetCandidateId !== null
      && !candidates.some((candidate) => candidate.candidate_id === rejectTargetCandidateId)
    ) {
      setRejectTargetCandidateId(null)
      setRejectReason('')
      setRejectError(null)
    }
  }, [candidates, rejectTargetCandidateId])

  // Clear stale inspectorState whenever its row disappears from the visible model (filtered out or retired).
  useEffect(() => {
    if (
      inspectorState
      && !visibleRows.some((item) => item.candidateId === inspectorState.candidateId)
    ) {
      setInspectorState(null)
    }
  }, [inspectorState, visibleRows])

  // Only sync an already-open Inspector Drawer when activeCandidateId genuinely changes,
  // avoiding clobbering a cross-row Inspect click before React Router commits the navigation.
  useEffect(() => {
    const previousActiveId = prevActiveCandidateIdRef.current
    prevActiveCandidateIdRef.current = activeCandidateId
    if (previousActiveId === activeCandidateId) {
      return
    }
    if (!inspectorState) {
      return
    }
    if (!activeCandidateId) {
      setInspectorState(null)
      return
    }
    if (inspectorState.candidateId === activeCandidateId) {
      return
    }
    const nextRow = visibleRows.find((item) => item.candidateId === activeCandidateId)
    if (!nextRow) {
      setInspectorState(null)
      return
    }
    setInspectorState((current) => {
      if (!current) {
        return null
      }
      if (current.mode === 'record' || current.mode === 'context') {
        return {
          ...current,
          candidateId: nextRow.candidateId,
          mode: 'record',
          fieldPath: null,
          anchorEl: null,
          contextProjection: undefined,
        }
      }
      const matchingCell = current.fieldPath
        ? nextRow.cells.find((cell) => cell.hasField && cell.fieldPath === current.fieldPath)
        : null
      const fallbackCell = nextRow.cells.find((cell) => cell.hasField) ?? null
      return {
        ...current,
        candidateId: nextRow.candidateId,
        mode: fallbackCell ? 'field' : 'record',
        fieldPath: (matchingCell ?? fallbackCell)?.fieldPath ?? null,
        anchorEl: null,
        contextProjection: undefined,
      }
    })
  }, [activeCandidateId, inspectorState, visibleRows])

  const selectCandidate = useCallback((candidateId: string) => {
    if (activeCandidateId !== candidateId) {
      setActiveCandidate(candidateId)
    }
  }, [activeCandidateId, setActiveCandidate])

  const overrideCell = useMemo(() => {
    if (!overrideTarget) {
      return null
    }
    const row = model.rows.find((item) => item.candidateId === overrideTarget.candidateId)
    return row?.cells.find((item) => item.fieldPath === overrideTarget.fieldPath) ?? null
  }, [model, overrideTarget])

  const overrideTargets = overrideCell?.overrideTargets ?? []
  const overrideCvPickerPaths = overrideCell?.cvPickerPaths ?? []
  const overrideTypeaheadPickerPaths = overrideCell?.typeaheadPickerPaths ?? []
  const overrideCvResolutionValues = overrideCell?.resolution?.values ?? []

  const cvPickerContext = useMemo(() => {
    if (!cvPickerTarget) {
      return null
    }
    const row = model.rows.find((item) => item.candidateId === cvPickerTarget.candidateId)
    const cell = row?.cells.find((item) => item.fieldPath === cvPickerTarget.fieldPath) ?? null
    const candidate = candidates.find((item) => item.candidate_id === cvPickerTarget.candidateId) ?? null
    const projectionRef = candidate?.projection_ref ?? null
    const envelopeId = projectionRef?.envelope_id ?? row?.contextCell.value.envelopeId ?? null
    const objectId = projectionRef?.object_id ?? row?.contextCell.value.objectId ?? null
    const envelopeRevision = projectionRef?.envelope_revision ?? row?.contextCell.value.envelopeRevision ?? 1
    const pickerPaths = cell?.cvPickerPaths ?? []
    if (!envelopeId || !objectId || pickerPaths.length === 0) {
      return null
    }
    return {
      envelopeId,
      objectId,
      envelopeRevision,
      pickerPaths,
      resolutionValues: cell?.resolution?.values ?? [],
      recordLabel: row?.contextCell.value.identityLabel ?? candidate?.display_label ?? null,
    }
  }, [candidates, cvPickerTarget, model])

  const typeaheadPickerContext = useMemo(() => {
    if (!typeaheadPickerTarget) {
      return null
    }
    const row = model.rows.find((item) => item.candidateId === typeaheadPickerTarget.candidateId)
    const cell = row?.cells.find((item) => item.fieldPath === typeaheadPickerTarget.fieldPath) ?? null
    const candidate = candidates.find((item) => item.candidate_id === typeaheadPickerTarget.candidateId) ?? null
    const projectionRef = candidate?.projection_ref ?? null
    const envelopeId = projectionRef?.envelope_id ?? row?.contextCell.value.envelopeId ?? null
    const objectId = projectionRef?.object_id ?? row?.contextCell.value.objectId ?? null
    const envelopeRevision = projectionRef?.envelope_revision ?? row?.contextCell.value.envelopeRevision ?? 1
    const pickerPaths = cell?.typeaheadPickerPaths ?? []
    if (!envelopeId || !objectId || pickerPaths.length === 0) {
      return null
    }
    return {
      envelopeId,
      objectId,
      envelopeRevision,
      pickerPaths,
      resolutionValues: cell?.resolution?.values ?? [],
      candidateMatches: cell?.fieldValidation?.candidate_matches ?? [],
      recordLabel: row?.contextCell.value.identityLabel ?? candidate?.display_label ?? null,
    }
  }, [candidates, model, typeaheadPickerTarget])

  useEffect(() => {
    if (cvPickerTarget && !cvPickerContext) {
      setCvPickerTarget(null)
      setCvPickerError(null)
    }
  }, [cvPickerContext, cvPickerTarget])

  useEffect(() => {
    if (typeaheadPickerTarget && !typeaheadPickerContext) {
      setTypeaheadPickerTarget(null)
      setTypeaheadPickerError(null)
    }
  }, [typeaheadPickerContext, typeaheadPickerTarget])

  useEffect(() => {
    if (
      overrideTarget
      && overrideTargets.length === 0
      && overrideCvPickerPaths.length === 0
      && overrideTypeaheadPickerPaths.length === 0
    ) {
      setOverrideTarget(null)
      setOverrideError(null)
    }
  }, [
    overrideCvPickerPaths.length,
    overrideTarget,
    overrideTargets.length,
    overrideTypeaheadPickerPaths.length,
  ])

  const submitCvSelection = useCallback(async (
    target: CvPickerTarget,
    pickerPath: string,
    candidateKey: string,
    expectedRevision: number,
  ): Promise<boolean> => {
    setCvPickerSaving(true)
    setCvPickerError(null)
    try {
      await autosave.submitEnvelopeEdit(target.candidateId, {
        fieldPath: pickerPath,
        operation: 'replace_identity',
        candidateKey,
        expectedRevision,
      })
      setCvPickerTarget(null)
      return true
    } catch (error) {
      setCvPickerTarget(target)
      setCvPickerError(error instanceof Error ? error.message : String(error))
      return false
    } finally {
      setCvPickerSaving(false)
    }
  }, [autosave])

  const submitCvElementRemoval = useCallback(async (
    target: CvPickerTarget,
    value: DomainEnvelopeReviewResolvedValue,
    expectedRevision: number,
  ) => {
    setCvPickerSaving(true)
    setCvPickerError(null)
    try {
      const patch = horizontalGridRemoveElementPatch(value)
      await autosave.submitEnvelopeEdit(target.candidateId, {
        fieldPath: patch.field_path,
        operation: patch.operation,
        before: patch.before,
        value: patch.value,
        expectedRevision,
      })
      setCvPickerTarget(null)
    } catch (error) {
      setCvPickerTarget(target)
      setCvPickerError(error instanceof Error ? error.message : String(error))
    } finally {
      setCvPickerSaving(false)
    }
  }, [autosave])

  const submitTypeaheadSelection = useCallback(async (
    target: CvPickerTarget,
    pickerPath: string,
    candidateKey: string,
    expectedRevision: number,
  ): Promise<boolean> => {
    const saveSeq = ++typeaheadSaveSeqRef.current
    setTypeaheadPickerSaving(true)
    setTypeaheadPickerError(null)
    try {
      await autosave.submitEnvelopeEdit(target.candidateId, {
        fieldPath: pickerPath,
        operation: 'replace_identity',
        candidateKey,
        expectedRevision,
      })
      setTypeaheadPickerTarget((current) => (current?.openedAt === target.openedAt ? null : current))
      return true
    } catch (error) {
      if (typeaheadPickerTargetRef.current?.openedAt === target.openedAt) {
        setTypeaheadPickerError(error instanceof Error ? error.message : String(error))
      }
      return false
    } finally {
      if (typeaheadSaveSeqRef.current === saveSeq) {
        setTypeaheadPickerSaving(false)
      }
    }
  }, [autosave])

  const submitTypeaheadElementRemoval = useCallback(async (
    target: CvPickerTarget,
    value: DomainEnvelopeReviewResolvedValue,
    expectedRevision: number,
  ) => {
    const saveSeq = ++typeaheadSaveSeqRef.current
    setTypeaheadPickerSaving(true)
    setTypeaheadPickerError(null)
    try {
      const patch = horizontalGridRemoveElementPatch(value)
      await autosave.submitEnvelopeEdit(target.candidateId, {
        fieldPath: patch.field_path,
        operation: patch.operation,
        before: patch.before,
        value: patch.value,
        expectedRevision,
      })
      setTypeaheadPickerTarget((current) => (current?.openedAt === target.openedAt ? null : current))
    } catch (error) {
      if (typeaheadPickerTargetRef.current?.openedAt === target.openedAt) {
        setTypeaheadPickerError(error instanceof Error ? error.message : String(error))
      }
    } finally {
      if (typeaheadSaveSeqRef.current === saveSeq) {
        setTypeaheadPickerSaving(false)
      }
    }
  }, [autosave])

  // A curator override is one atomic edit of every identity key of one value
  // (horizontalGridOverridePatch), or all of them cleared to remove it. It goes
  // through autosave, at the envelope's latest revision. A rejection (e.g. a
  // missing name) is shown in the editor, which stays open.
  const submitOverride = useCallback(async (
    target: OverrideTarget,
    patch: HorizontalGridOverridePatch,
  ) => {
    setOverrideSaving(true)
    setOverrideError(null)
    try {
      await autosave.submitEnvelopeEdit(target.candidateId, {
        fieldPath: patch.field_path,
        operation: patch.operation,
        before: patch.before,
        value: patch.value,
      })
      setOverrideTarget((current) => (current?.openedAt === target.openedAt ? null : current))
    } catch (error) {
      // The editor opens (or stays open) on the backend's words unless superseded by another editor.
      if (cvPickerTargetRef.current === null && typeaheadPickerTargetRef.current === null) {
        setOverrideTarget((current) => (
          current && current.openedAt !== target.openedAt ? current : target
        ))
        setOverrideError(error instanceof Error ? error.message : String(error))
      }
    } finally {
      setOverrideSaving(false)
    }
  }, [autosave])

  const openFieldEditor = useCallback((
    candidateId: string,
    cell: HorizontalGridRow['cells'][number],
    editableField: CurationDraftField,
  ) => {
    const cvPaths = cell.cvPickerPaths ?? []
    const typeaheadPaths = cell.typeaheadPickerPaths ?? []
    if (cvPaths.length > 0 && typeaheadPaths.length === 0 && cell.overrideTargets.length === 0) {
      setCvPickerError(null)
      setCvPickerTarget({
        candidateId,
        fieldPath: cell.fieldPath,
        fieldLabel: editableField.label,
        initialPickerPath: cvPaths[0] ?? null,
        openedAt: Date.now(),
      })
      return
    }
    if (typeaheadPaths.length > 0 && cvPaths.length === 0 && cell.overrideTargets.length === 0) {
      setTypeaheadPickerError(null)
      setTypeaheadPickerTarget({
        candidateId,
        fieldPath: cell.fieldPath,
        fieldLabel: editableField.label,
        initialPickerPath: typeaheadPaths[0] ?? null,
        openedAt: Date.now(),
      })
      return
    }
    if (cell.overrideTargets.length > 0 || cvPaths.length > 0 || typeaheadPaths.length > 0) {
      setOverrideError(null)
      setOverrideTarget({
        candidateId,
        fieldPath: cell.fieldPath,
        fieldLabel: editableField.label,
        openedAt: Date.now(),
      })
      return
    }
    setEditingTarget({
      candidateId,
      fieldKey: editableField.field_key,
      fieldPath: cell.fieldPath,
    })
  }, [])

  const selectedEditor = useMemo(() => {
    if (!editingTarget) {
      return null
    }

    const candidate = candidateForRow(candidates, editingTarget.candidateId)
    const field = candidate.draft.fields.find((item) => item.field_key === editingTarget.fieldKey)
    if (!field) {
      throw new Error(
        `Horizontal grid editor cannot find candidate field '${editingTarget.fieldKey}'`,
      )
    }
    const canonicalPath = resolveEnvelopeFieldPath(field)
    if (canonicalPath !== editingTarget.fieldPath) {
      throw new Error(
        `Horizontal grid editor path '${editingTarget.fieldPath}' does not match '${canonicalPath}'`,
      )
    }

    const row = model.rows.find((item) => item.candidateId === editingTarget.candidateId) ?? null

    return {
      candidate,
      editorPack: getCurationAdapterEditorPack(candidate.adapter_key),
      field,
      recordLabel: row?.contextCell.value.identityLabel ?? candidate.display_label ?? null,
      unresolvedAssessments: (candidate.validation_summary_projections ?? []).flatMap((summary) =>
        summary.findings.filter((finding) => (finding.field_path === canonicalPath ||
          finding.field_path?.startsWith(`${canonicalPath}[`) || finding.field_path?.startsWith(`${canonicalPath}.`)) &&
          finding.code === 'validation_review.assessment_unresolved' && finding.finding_status === 'open')),
    }
  }, [candidates, editingTarget, model.rows])

  const openFieldInspector = useCallback((
    row: HorizontalGridRow,
    fieldPath: string | null,
    options?: {
      anchorEl?: HTMLElement | null
      initialTab?: InspectorTabKey
      focusEvidence?: boolean
    },
  ) => {
    const targetCell = fieldPath
      ? (row.cells.find((item) => item.hasField && item.fieldPath === fieldPath) ?? null)
      : null

    setInspectorState({
      candidateId: row.candidateId,
      mode: targetCell ? 'field' : 'record',
      fieldPath: targetCell?.fieldPath ?? null,
      anchorEl: options?.anchorEl ?? null,
      initialTab: options?.initialTab ?? 'evidence',
      tabRequestId: nextTabRequestId(),
    })

    if (options?.focusEvidence && targetCell) {
      const projection = targetCell.evidence.find(
        (item) => buildNavigationCommandFromEnvelopeEvidenceProjection(item) !== null,
      )
      if (projection) {
        const command = buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
        if (command) {
          onEnsurePdfVisible?.()
          dispatchEvidenceNavigationCommand(command, {
            source: 'horizontal-curation-grid',
            candidateId: row.candidateId,
            objectId: projection.object_id,
            fieldKey: targetCell.fieldKey,
            fieldPath: targetCell.fieldPath,
          })
        }
      }
    }
  }, [nextTabRequestId, onEnsurePdfVisible])

  const openRejectDialog = useCallback((candidateId: string) => {
    selectCandidate(candidateId)
    setRejectReason('')
    setRejectError(null)
    setRejectTargetCandidateId(candidateId)
  }, [selectCandidate])

  const handleConfirmReject = useCallback(async () => {
    if (!rejectTargetCandidateId || !onRejectCandidate) {
      setRejectTargetCandidateId(null)
      return
    }
    setRejectSubmitting(true)
    setRejectError(null)
    try {
      const outcome = await onRejectCandidate(
        rejectTargetCandidateId,
        rejectReason.trim() || null,
      )
      if (outcome !== false) {
        setRejectTargetCandidateId(null)
        setRejectReason('')
        setRejectError(null)
      } else {
        setRejectError('Unable to reject this record. Check the error notice and try again.')
      }
    } catch (error) {
      setRejectError(error instanceof Error ? error.message : 'Unable to reject this record.')
    } finally {
      setRejectSubmitting(false)
    }
  }, [onRejectCandidate, rejectReason, rejectTargetCandidateId])

  const inspectorTarget = useMemo<HorizontalGridEvidencePopoverTarget | null>(() => {
    if (!inspectorState) {
      return null
    }

    const row = model.rows.find((item) => item.candidateId === inspectorState.candidateId)
    if (!row) {
      return null
    }

    const candidate = candidates.find((item) => item.candidate_id === row.candidateId) ?? null
    const candidateStatus = row.contextCell.value.candidateStatus
    const canAccept = canAcceptCandidate ? canAcceptCandidate(row.candidateId) : false

    const fieldColumnsByKey = new Map(
      model.columns.filter((col) => col.kind === 'field').map((col) => [col.key, col]),
    )
    const isContextScope = inspectorState.mode === 'context' && Boolean(inspectorState.contextProjection)
    const activeCell = inspectorState.mode === 'field'
      ? (inspectorState.fieldPath
          ? row.cells.find((item) => item.hasField && item.fieldPath === inspectorState.fieldPath)
          : null) ?? row.cells.find((item) => item.hasField) ?? null
      : null
    const isRecordScope = !isContextScope && (inspectorState.mode === 'record' || !activeCell)

    const fieldOptions: InspectorFieldOption[] = [
      {
        key: RECORD_INSPECTOR_CHIP_KEY,
        label: 'Record',
        state: null,
        active: isRecordScope,
        onSelect: () => {
          setInspectorState((current) => current ? {
            ...current,
            mode: 'record',
            fieldPath: null,
            contextProjection: undefined,
          } : null)
        },
      },
      ...row.cells
        .filter((cell) => cell.hasField)
        .map((cell) => {
          const col = fieldColumnsByKey.get(cell.columnKey)
          const draftField = candidate?.draft.fields.find((item) => item.field_key === cell.fieldKey) ?? null
          return {
            key: cell.fieldPath,
            label: draftField?.label ?? col?.label ?? cell.fieldPath,
            state: cell.state,
            active: !isContextScope && !isRecordScope && activeCell?.fieldPath === cell.fieldPath,
            onSelect: () => {
              setInspectorState((current) => current ? {
                ...current,
                mode: 'field',
                fieldPath: cell.fieldPath,
                contextProjection: undefined,
              } : null)
            },
          }
        }),
    ]

    const sharedHeaderProps = {
      sessionId: candidate?.session_id,
      candidateId: row.candidateId,
      anchorEl: inspectorState.anchorEl ?? null,
      recordTitle: row.contextCell.value.identityLabel,
      recordSubtitle: row.contextCell.value.secondaryLabel,
      recordRationale: row.contextCell.value.rationale?.value ?? null,
      candidateStatus,
      canAccept,
      decisionPending,
      onAccept: onAcceptCandidate
        ? () => {
            void onAcceptCandidate(row.candidateId)
          }
        : undefined,
      onReject: onRejectCandidate
        ? () => openRejectDialog(row.candidateId)
        : undefined,
      initialTab: inspectorState.initialTab,
      tabRequestId: inspectorState.tabRequestId,
      fields: fieldOptions,
      isSaving: autosave.isSaving,
    }

    if (isContextScope && inspectorState.contextProjection) {
      const projection = inspectorState.contextProjection
      return {
        ...sharedHeaderProps,
        scope: 'context',
        canonicalFieldValue: null,
        extractorComparison: null,
        fieldLabel: contextEvidenceLabel(projection),
        fieldValue: row.contextCell.value.identityLabel,
        onEvidence: (selectedProjection) => {
          const selectedCommand = buildNavigationCommandFromEnvelopeEvidenceProjection(selectedProjection)
          if (!selectedCommand) {
            return
          }
          onEnsurePdfVisible?.()
          dispatchEvidenceNavigationCommand(selectedCommand, {
            source: 'horizontal-curation-grid-context',
            candidateId: row.candidateId,
            objectId: selectedProjection.object_id,
            fieldPath: contextEvidenceFieldPath(selectedProjection),
          })
        },
        projections: [projection],
        resolutionValues: [],
        sourceMention: null,
        state: null,
        validatorResolved: false,
        validationMessages: [],
      }
    }

    if (isRecordScope || !activeCell) {
      const evidenceGroups = groupedEvidenceForRow(row)
      const groupsByRepresentativeAnchorId = new Map(
        evidenceGroups.map((group) => [group.representative.anchor_id, group]),
      )
      const projectionLabels: Record<string, string> = {}
      for (const group of evidenceGroups) {
        const labels = new Set<string>()
        for (const projection of group.projections) {
          const matchingCells = row.cells.filter((cell) => (
            cell.hasField && cell.evidence.some((item) => item.anchor_id === projection.anchor_id)
          ))
          if (matchingCells.length > 0) {
            for (const cell of matchingCells) {
              const col = fieldColumnsByKey.get(cell.columnKey)
              const draftField = candidate?.draft.fields.find((item) => item.field_key === cell.fieldKey) ?? null
              labels.add(draftField?.label ?? col?.label ?? cell.fieldPath)
            }
          } else {
            labels.add(contextEvidenceLabel(projection))
          }
        }
        projectionLabels[group.representative.anchor_id] = [...labels].join(', ')
      }

      return {
        ...sharedHeaderProps,
        scope: 'record',
        canonicalFieldValue: null,
        extractorComparison: null,
        fieldLabel: 'Record',
        fieldValue: row.contextCell.value.identityLabel,
        onEvidence: (selectedProjection) => {
          const selectedCommand = buildNavigationCommandFromEnvelopeEvidenceProjection(selectedProjection)
          if (!selectedCommand) {
            return
          }
          const groupProjections = groupsByRepresentativeAnchorId.get(selectedProjection.anchor_id)?.projections
            ?? [selectedProjection]
          const matchingCell = groupProjections.reduce<HorizontalGridRow['cells'][number] | null>(
            (found, projection) => found ?? (row.cells.find((cell) => (
              cell.hasField && cell.evidence.some((item) => item.anchor_id === projection.anchor_id)
            )) ?? null),
            null,
          )
          onEnsurePdfVisible?.()
          dispatchEvidenceNavigationCommand(selectedCommand, {
            source: matchingCell ? 'horizontal-curation-grid' : 'horizontal-curation-grid-context',
            candidateId: row.candidateId,
            objectId: selectedProjection.object_id,
            ...(matchingCell ? { fieldKey: matchingCell.fieldKey } : {}),
            fieldPath: matchingCell?.fieldPath ?? contextEvidenceFieldPath(selectedProjection),
          })
        },
        projections: evidenceGroups.map((group) => group.representative),
        projectionLabels,
        resolutionValues: [],
        sourceMention: row.contextCell.value.identityLabel,
        state: recordStateForRow(row, candidate),
        curatorOverride: false,
        validatorResolved: false,
        validationMessages: row.validation.summaries.flatMap((summary) => summary.messages),
        candidateMatches: collectRowCandidateMatches(row.cells),
      }
    }

    const column = fieldColumnsByKey.get(activeCell.columnKey)
    const field = candidate?.draft.fields.find((item) => item.field_key === activeCell.fieldKey) ?? null
    const readOnly = activeCell.readOnly ?? true
    const [onlyTarget] = activeCell.overrideTargets
    const removableOverride = activeCell.overrideTargets.length === 1 && onlyTarget?.curator_override
      ? onlyTarget
      : null

    return {
      ...sharedHeaderProps,
      scope: 'field',
      canonicalFieldValue: field
        && activeCell.extractorComparison?.outcome !== 'unresolved'
        && activeCell.displayText !== HORIZONTAL_GRID_UNRESOLVED_TEXT
        ? activeCell.displayText
        : null,
      extractorComparison: activeCell.extractorComparison,
      fieldLabel: field?.label ?? column?.label ?? activeCell.fieldPath,
      fieldValue: activeCell.displayText ?? '—',
      onEvidence: (projection) => {
        const command = buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
        if (!command) {
          return
        }
        onEnsurePdfVisible?.()
        dispatchEvidenceNavigationCommand(command, {
          source: 'horizontal-curation-grid',
          candidateId: row.candidateId,
          objectId: projection.object_id,
          fieldKey: field?.field_key ?? null,
          fieldPath: activeCell.fieldPath,
        })
      },
      projections: activeCell.evidence,
      resolutionValues: activeCell.resolution?.values ?? [],
      sourceMention: row.contextCell.value.identityLabel,
      state: activeCell.state,
      curatorOverride: activeCell.curatorOverride,
      validatorResolved: !activeCell.staleValidation
        && activeCell.validation.statuses.some((status) => status === 'resolved')
        && activeCell.validation.statuses.every((status) => (
          status === 'resolved' || status === 'waived'
        )),
      validationMessages: activeCell.validation.summaries.flatMap((summary) => summary.messages),
      candidateMatches: activeCell.fieldValidation?.candidate_matches ?? [],
      canEdit: Boolean(field && !readOnly),
      onEdit: field && !readOnly
        ? () => openFieldEditor(row.candidateId, activeCell, field)
        : undefined,
      canRemoveOverride: Boolean(removableOverride),
      onRemoveOverride: removableOverride
        ? () => {
            void submitOverride(
              {
                candidateId: row.candidateId,
                fieldPath: activeCell.fieldPath,
                fieldLabel: field?.label ?? column?.label ?? activeCell.fieldPath,
                openedAt: Date.now(),
              },
              horizontalGridRemoveOverridePatch(removableOverride),
            )
          }
        : undefined,
    }
  }, [
    autosave.isSaving,
    canAcceptCandidate,
    candidates,
    decisionPending,
    inspectorState,
    model.columns,
    model.rows,
    onAcceptCandidate,
    onEnsurePdfVisible,
    onRejectCandidate,
    openFieldEditor,
    openRejectDialog,
    submitOverride,
  ])

  const renderFieldCell = useCallback((args: HorizontalGridFieldRenderArgs) => {
    const { field } = canonicalFieldForCell(candidates, args)
    return (
      <HorizontalGridFieldCellContent
        active={activeCandidateId === args.row.candidateId}
        candidateStatus={args.row.contextCell.value.candidateStatus}
        cell={args.cell}
        field={field}
        onSelect={() => selectCandidate(args.row.candidateId)}
        showIdentifiers={gridProps.showIdentifiers ?? true}
        state={args.cell.state}
      />
    )
  }, [activeCandidateId, candidates, gridProps.showIdentifiers, selectCandidate])

  const renderCellActions = useCallback((args: HorizontalGridFieldRenderArgs) => {
    const { candidate, field } = canonicalFieldForCell(candidates, args)

    return (
      <HorizontalGridCellActions
        cell={args.cell}
        field={field}
        isSaving={autosave.isSaving}
        recordLabel={args.row.contextCell.value.identityLabel}
        onEdit={(editableField) => {
          setInspectorState(null)
          openFieldEditor(candidate.candidate_id, args.cell, editableField)
        }}
        onDetails={(anchorEl) => {
          openFieldInspector(args.row, args.cell.fieldPath, {
            anchorEl,
            initialTab: 'evidence',
            focusEvidence: true,
          })
        }}
        onRemoveOverride={(value) => {
          // Clearing every identity key withdraws the override; the backend
          // returns the value to unresolved.
          void submitOverride(
            {
              candidateId: candidate.candidate_id,
              fieldPath: args.cell.fieldPath,
              fieldLabel: field?.label ?? args.column.label,
              openedAt: Date.now(),
            },
            horizontalGridRemoveOverridePatch(value),
          )
        }}
        onSelect={() => selectCandidate(candidate.candidate_id)}
      />
    )
  }, [autosave.isSaving, candidates, openFieldEditor, openFieldInspector, selectCandidate, submitOverride])

  const renderContextCell = useCallback(({ cell, row }: HorizontalGridContextRenderArgs) => (
    <HorizontalGridContextCellContent
      active={activeCandidateId === row.candidateId}
      cell={cell}
      onEvidence={(projection, command, anchorEl) => {
        setInspectorState({
          candidateId: row.candidateId,
          mode: 'context',
          fieldPath: null,
          contextProjection: projection,
          anchorEl,
          initialTab: 'evidence',
          tabRequestId: nextTabRequestId(),
        })
        if (command) {
          onEnsurePdfVisible?.()
          dispatchEvidenceNavigationCommand(command, {
            source: 'horizontal-curation-grid-context',
            candidateId: row.candidateId,
            objectId: projection.object_id,
            fieldPath: contextEvidenceFieldPath(projection),
          })
        }
      }}
      onInspect={(anchorEl) => {
        openFieldInspector(row, null, {
          anchorEl,
          initialTab: 'evidence',
        })
      }}
      onSelect={() => selectCandidate(row.candidateId)}
    />
  ), [activeCandidateId, nextTabRequestId, onEnsurePdfVisible, openFieldInspector, selectCandidate])

  const renderRowActions = useCallback((row: HorizontalGridRow) => {
    const { candidateStatus, envelopeId, identityLabel, objectId } = row.contextCell.value
    const retirableRecord = envelopeId && objectId
      ? retirableByKey.get(retirableRecordKey(envelopeId, objectId)) ?? null
      : null
    const isAccepted = candidateStatus === 'accepted'
    const isRejected = candidateStatus === 'rejected'
    const canAccept = Boolean(onAcceptCandidate && canAcceptCandidate?.(row.candidateId))
    const canReject = Boolean(onRejectCandidate && !isRejected)
    const menuOpenForRow = rowMenuTarget?.row.candidateId === row.candidateId

    return (
      <Stack
        direction="row"
        spacing={0.5}
        sx={{ alignItems: 'center', justifyContent: 'flex-end' }}
      >
        <Tooltip
          title={
            isAccepted
              ? 'Accepted'
              : canAccept
                ? `Accept ${stripScientificMarkup(identityLabel)}`
                : 'Resolve blocking validation issues before accepting'
          }
        >
          <span>
            <IconButton
              aria-label="Accept record"
              aria-pressed={isAccepted}
              data-status={candidateStatus}
              disabled={decisionPending || !canAccept}
              onClick={(event) => {
                event.stopPropagation()
                selectCandidate(row.candidateId)
                void onAcceptCandidate?.(row.candidateId)
              }}
              size="small"
              sx={(theme) => ({
                width: 26,
                height: 26,
                p: 0,
                borderRadius: '5px',
                border: '1px solid',
                borderColor: isAccepted ? theme.palette.success.main : theme.palette.divider,
                backgroundColor: isAccepted
                  ? theme.palette.success.main
                  : theme.palette.mode === 'dark'
                    ? alpha(theme.palette.common.white, 0.05)
                    : theme.palette.background.paper,
                color: isAccepted ? theme.palette.common.white : theme.palette.text.secondary,
                '&.Mui-disabled': isAccepted
                  ? {
                      backgroundColor: theme.palette.success.main,
                      borderColor: theme.palette.success.main,
                      color: theme.palette.common.white,
                      opacity: 0.9,
                    }
                  : {
                      opacity: 0.38,
                    },
                '&:hover:not(.Mui-disabled)': {
                  backgroundColor: alpha(theme.palette.success.main, 0.14),
                  borderColor: theme.palette.success.main,
                  color: theme.palette.success.main,
                },
              })}
            >
              <CheckRoundedIcon sx={{ fontSize: 15 }} />
            </IconButton>
          </span>
        </Tooltip>

        <Tooltip title={isRejected ? 'Rejected' : `Reject ${identityLabel}`}>
          <span>
            <IconButton
              aria-label="Reject record"
              aria-pressed={isRejected}
              data-status={candidateStatus}
              disabled={decisionPending || !canReject}
              onClick={(event) => {
                event.stopPropagation()
                openRejectDialog(row.candidateId)
              }}
              size="small"
              sx={(theme) => ({
                width: 26,
                height: 26,
                p: 0,
                borderRadius: '5px',
                border: '1px solid',
                borderColor: isRejected ? theme.palette.error.main : theme.palette.divider,
                backgroundColor: isRejected
                  ? theme.palette.error.main
                  : theme.palette.mode === 'dark'
                    ? alpha(theme.palette.common.white, 0.05)
                    : theme.palette.background.paper,
                color: isRejected ? theme.palette.common.white : theme.palette.text.secondary,
                '&.Mui-disabled': isRejected
                  ? {
                      backgroundColor: theme.palette.error.main,
                      borderColor: theme.palette.error.main,
                      color: theme.palette.common.white,
                      opacity: 0.9,
                    }
                  : {
                      opacity: 0.38,
                    },
                '&:hover:not(.Mui-disabled)': {
                  backgroundColor: alpha(theme.palette.error.main, 0.14),
                  borderColor: theme.palette.error.main,
                  color: theme.palette.error.main,
                },
              })}
            >
              <CloseRoundedIcon sx={{ fontSize: 15 }} />
            </IconButton>
          </span>
        </Tooltip>

        <Tooltip title={`Row actions for ${identityLabel}`}>
          <IconButton
            aria-expanded={menuOpenForRow ? 'true' : undefined}
            aria-haspopup="menu"
            aria-label="Row actions"
            onClick={(event) => {
              event.stopPropagation()
              selectCandidate(row.candidateId)
              setRowMenuTarget({
                anchorEl: event.currentTarget,
                row,
                retirableRecord,
              })
            }}
            size="small"
            sx={(theme) => ({
              width: 26,
              height: 26,
              p: 0,
              borderRadius: '5px',
              color: theme.palette.text.secondary,
              '&:hover': {
                backgroundColor: theme.palette.action.hover,
                color: theme.palette.text.primary,
              },
            })}
          >
            <MoreHorizRoundedIcon sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>
      </Stack>
    )
  }, [
    canAcceptCandidate,
    decisionPending,
    onAcceptCandidate,
    onRejectCandidate,
    openRejectDialog,
    retirableByKey,
    rowMenuTarget,
    selectCandidate,
  ])

  const rowMenuNavigable = rowMenuTarget
    ? firstNavigableProjectionForRow(rowMenuTarget.row)
    : null

  return (
    <>
      <HorizontalCurationGrid
        {...gridProps}
        columnFilters={columnFilters}
        model={model}
        onColumnFiltersChange={handleColumnFiltersChange}
        onSelectCandidate={selectCandidate}
        onSortStateChange={handleSortStateChange}
        selectedCandidateId={activeCandidateId}
        sortState={sortState}
        renderCellActions={renderCellActions}
        renderContextCell={renderContextCell}
        renderFieldCell={renderFieldCell}
        renderRowActions={renderRowActions}
        rowActionsLabel="Decision"
      />
      <HorizontalGridEvidencePopover
        documentFiles={session.document.files}
        onReviewChanged={onReviewChanged}
        beforeReviewChange={async () => {
          if (!await autosave.flush()) {
            throw new Error('Save your current edits before requesting validation.')
          }
        }}
        onClose={() => setInspectorState(null)}
        target={inspectorTarget}
      />
      <HorizontalGridFieldEditorDialog
        autosaveWarning={autosave.warning}
        fieldConflict={
          selectedEditor
            ? autosave.getFieldConflict(selectedEditor.candidate.candidate_id, selectedEditor.field.field_key)
            : null
        }
        editorPack={selectedEditor?.editorPack ?? null}
        field={selectedEditor?.field ?? null}
        recordLabel={selectedEditor?.recordLabel ?? null}
        unresolvedAssessments={selectedEditor?.unresolvedAssessments ?? []}
        isSaving={autosave.isSaving}
        onRefreshConflict={async (value, confirmUnresolved, revertToSeed) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor change requires an editable field')
          }
          const { candidate, field } = selectedEditor
          const refreshed = await autosave.refreshFieldConflict(candidate.candidate_id, field.field_key, {
            field_key: field.field_key,
            ...(revertToSeed ? { revert_to_seed: true } : { value }),
            ...(confirmUnresolved ? { confirm_unresolved: true } : {}),
          })
          if (refreshed) {
            setEditingTarget(null)
          }
          return refreshed
        }}
        onConfirmConflict={async (value, confirmUnresolved, revertToSeed) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor change requires an editable field')
          }
          const { candidate, field } = selectedEditor
          const saved = await autosave.confirmFieldConflict(candidate.candidate_id, field.field_key, {
            field_key: field.field_key,
            ...(revertToSeed ? { revert_to_seed: true } : { value }),
            ...(confirmUnresolved ? { confirm_unresolved: true } : {}),
          })
          if (saved) {
            setEditingTarget(null)
          }
          return saved
        }}
        onDiscardConflict={async () => {
          if (!selectedEditor) {
            return true
          }
          const { candidate, field } = selectedEditor
          const discarded = await autosave.discardFieldConflict(candidate.candidate_id, field.field_key)
          if (discarded) {
            setEditingTarget(null)
          }
          return discarded
        }}
        onSave={async (value, confirmUnresolved) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor change requires an editable field')
          }
          const { candidate, field } = selectedEditor
          autosave.queueFieldChange({
            field_key: field.field_key,
            value,
            ...(confirmUnresolved ? { confirm_unresolved: true } : {}),
          })
          const flushSucceeded = await autosave.flush()
          const fieldSaved =
            flushSucceeded
            || (
              !autosave.isFieldPendingOrConflicted(candidate.candidate_id, field.field_key)
              && !autosave.wasFieldRejected(candidate.candidate_id, field.field_key)
            )
          if (fieldSaved) {
            setEditingTarget(null)
          }
          return fieldSaved
        }}
        onClose={() => setEditingTarget(null)}
        onRevert={async (confirmUnresolved) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor revert requires an editable field')
          }
          const { candidate, field } = selectedEditor
          autosave.queueFieldChange({
            field_key: field.field_key,
            revert_to_seed: true,
            ...(confirmUnresolved ? { confirm_unresolved: true } : {}),
          })
          const flushSucceeded = await autosave.flush()
          const fieldSaved =
            flushSucceeded
            || (
              !autosave.isFieldPendingOrConflicted(candidate.candidate_id, field.field_key)
              && !autosave.wasFieldRejected(candidate.candidate_id, field.field_key)
            )
          if (fieldSaved) {
            setEditingTarget(null)
          }
          return fieldSaved
        }}
        open={editingTarget !== null}
      />
      {overrideTarget ? (
        <HorizontalGridOverrideEditorDialog
          candidateMatches={overrideCell?.fieldValidation?.candidate_matches ?? []}
          cvPickerPaths={overrideCvPickerPaths}
          typeaheadPickerPaths={overrideTypeaheadPickerPaths}
          cvResolutionValues={overrideCvResolutionValues}
          error={overrideError}
          fieldLabel={overrideTarget.fieldLabel}
          fieldPath={overrideTarget.fieldPath}
          isSaving={overrideSaving}
          key={`${overrideTarget.candidateId}:${overrideTarget.fieldPath}:${overrideTarget.openedAt}`}
          onClose={() => {
            setOverrideTarget(null)
            setOverrideError(null)
          }}
          onOpenCvPicker={(pickerPath) => {
            const current = overrideTarget
            setOverrideTarget(null)
            setOverrideError(null)
            setCvPickerError(null)
            setCvPickerTarget({
              candidateId: current.candidateId,
              fieldPath: current.fieldPath,
              fieldLabel: current.fieldLabel,
              initialPickerPath: pickerPath,
              openedAt: Date.now(),
            })
          }}
          onOpenTypeaheadPicker={(pickerPath) => {
            const current = overrideTarget
            setOverrideTarget(null)
            setOverrideError(null)
            setTypeaheadPickerError(null)
            setTypeaheadPickerTarget({
              candidateId: current.candidateId,
              fieldPath: current.fieldPath,
              fieldLabel: current.fieldLabel,
              initialPickerPath: pickerPath,
              openedAt: Date.now(),
            })
          }}
          onRemove={(value) => {
            void submitOverride(overrideTarget, horizontalGridRemoveOverridePatch(value))
          }}
          onRemoveElement={(value) => {
            void submitOverride(overrideTarget, horizontalGridRemoveElementPatch(value))
          }}
          onSave={(value, identity) => {
            void submitOverride(overrideTarget, horizontalGridOverridePatch(value, identity))
          }}
          onSelectValue={() => setOverrideError(null)}
          open
          targets={overrideTargets}
        />
      ) : null}
      {cvPickerTarget && cvPickerContext ? (
        <CVOptionPickerDialog
          envelopeId={cvPickerContext.envelopeId}
          envelopeRevision={cvPickerContext.envelopeRevision}
          fieldLabel={cvPickerTarget.fieldLabel}
          fieldPath={cvPickerTarget.fieldPath}
          initialPickerPath={cvPickerTarget.initialPickerPath}
          isSaving={cvPickerSaving}
          key={`${cvPickerTarget.candidateId}:${cvPickerTarget.fieldPath}:${cvPickerTarget.openedAt}`}
          objectId={cvPickerContext.objectId}
          onClearSaveError={() => setCvPickerError(null)}
          onClose={() => {
            setCvPickerTarget(null)
            setCvPickerError(null)
          }}
          onRemoveElement={(value, expectedRevision) => {
            void submitCvElementRemoval(cvPickerTarget, value, expectedRevision)
          }}
          onRevisionMismatch={() => onReviewChanged?.()}
          onSave={(pickerPath, candidateKey, expectedRevision) =>
            submitCvSelection(cvPickerTarget, pickerPath, candidateKey, expectedRevision)
          }
          open
          pickerPaths={cvPickerContext.pickerPaths}
          recordLabel={cvPickerContext.recordLabel}
          resolutionValues={cvPickerContext.resolutionValues}
          saveError={cvPickerError}
          sessionId={session.session_id}
        />
      ) : null}
      {typeaheadPickerTarget && typeaheadPickerContext ? (
        <TypeaheadOptionPickerDialog
          candidateMatches={typeaheadPickerContext.candidateMatches}
          envelopeId={typeaheadPickerContext.envelopeId}
          envelopeRevision={typeaheadPickerContext.envelopeRevision}
          fieldLabel={typeaheadPickerTarget.fieldLabel}
          fieldPath={typeaheadPickerTarget.fieldPath}
          initialPickerPath={typeaheadPickerTarget.initialPickerPath}
          isSaving={typeaheadPickerSaving}
          key={`${typeaheadPickerTarget.candidateId}:${typeaheadPickerTarget.fieldPath}:${typeaheadPickerTarget.openedAt}`}
          objectId={typeaheadPickerContext.objectId}
          onClearSaveError={() => setTypeaheadPickerError(null)}
          onClose={() => {
            setTypeaheadPickerTarget(null)
            setTypeaheadPickerError(null)
          }}
          onRemoveElement={(value, expectedRevision) => {
            void submitTypeaheadElementRemoval(typeaheadPickerTarget, value, expectedRevision)
          }}
          onRevisionMismatch={() => onReviewChanged?.()}
          onSave={(pickerPath, candidateKey, expectedRevision) =>
            submitTypeaheadSelection(typeaheadPickerTarget, pickerPath, candidateKey, expectedRevision)
          }
          open
          pickerPaths={typeaheadPickerContext.pickerPaths}
          recordLabel={typeaheadPickerContext.recordLabel}
          resolutionValues={typeaheadPickerContext.resolutionValues}
          saveError={typeaheadPickerError}
          sessionId={session.session_id}
        />
      ) : null}
      <Menu
        anchorEl={rowMenuTarget?.anchorEl ?? null}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        onClose={() => setRowMenuTarget(null)}
        open={rowMenuTarget !== null}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        <MenuItem
          onClick={() => {
            if (!rowMenuTarget) return
            const { row, anchorEl } = rowMenuTarget
            setRowMenuTarget(null)
            openFieldInspector(row, null, { anchorEl, initialTab: 'evidence' })
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Inspect record
        </MenuItem>
        <MenuItem
          disabled={!rowMenuNavigable}
          onClick={() => {
            if (!rowMenuTarget || !rowMenuNavigable) return
            const { row } = rowMenuTarget
            const { projection, fieldPath } = rowMenuNavigable
            setRowMenuTarget(null)
            const command = buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
            if (command) {
              onEnsurePdfVisible?.()
              dispatchEvidenceNavigationCommand(command, {
                source: 'horizontal-curation-grid',
                candidateId: row.candidateId,
                objectId: projection.object_id,
                fieldPath,
              })
            }
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Focus in paper
        </MenuItem>
        <MenuItem
          onClick={() => {
            if (!rowMenuTarget) return
            const { row, anchorEl } = rowMenuTarget
            setRowMenuTarget(null)
            openFieldInspector(row, null, { anchorEl, initialTab: 'validation' })
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Revalidate record
        </MenuItem>
        {rowMenuTarget?.retirableRecord ? (
          <Divider sx={{ my: 0.5 }} />
        ) : null}
        {rowMenuTarget?.retirableRecord ? (
          <MenuItem
            onClick={() => {
              if (!rowMenuTarget?.retirableRecord) return
              const target = rowMenuTarget
              setRowMenuTarget(null)
              setRemoveTarget({
                label: target.row.contextCell.value.identityLabel,
                record: target.retirableRecord!,
              })
            }}
            sx={{ color: 'error.main', fontSize: '0.75rem', minHeight: 32 }}
          >
            Remove record...
          </MenuItem>
        ) : null}
      </Menu>
      <RejectReasonDialog
        error={rejectError}
        onClose={() => {
          setRejectTargetCandidateId(null)
          setRejectError(null)
        }}
        onConfirm={() => {
          void handleConfirmReject()
        }}
        onReasonChange={(nextReason) => {
          setRejectReason(nextReason)
          if (rejectError) setRejectError(null)
        }}
        open={rejectTargetCandidateId !== null}
        reason={rejectReason}
        submitting={rejectSubmitting || decisionPending}
      />
      {removeTarget && activeRemoveRecord ? (
        <RemoveRecordDialog
          beforeChange={async () => {
            if (!await autosave.flush()) {
              throw new Error('Save your current edits before removing a record.')
            }
          }}
          key={`${activeRemoveRecord.envelope_id}:${activeRemoveRecord.target_id}`}
          onChanged={async () => {
            await onReviewChanged?.()
          }}
          onClose={() => setRemoveTarget(null)}
          open
          record={activeRemoveRecord}
          recordLabel={removeTarget.label}
        />
      ) : null}
    </>
  )
}
