import { useCallback, useEffect, useMemo, useState } from 'react'
import MoreVertIcon from '@mui/icons-material/MoreVert'
import { IconButton, Menu, MenuItem, Stack } from '@mui/material'

import { getCurationAdapterEditorPack } from '@/features/curation/adapters'
import {
  buildNavigationCommandFromEnvelopeEvidenceProjection,
  dispatchEvidenceNavigationCommand,
} from '@/features/curation/evidence'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import type {
  CurationCandidate,
  CurationDraftField,
  DomainEnvelopeEvidenceAnchorProjection,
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
} from './HorizontalGridEvidencePopover'
import HorizontalGridFieldEditorDialog from './HorizontalGridFieldEditorDialog'
import HorizontalGridOverrideEditorDialog from './HorizontalGridOverrideEditorDialog'
import HorizontalGridValidationPreviewRowActions from './HorizontalGridValidationPreviewRowActions'
import RemoveRecordDialog from './RemoveRecordDialog'
import { HORIZONTAL_GRID_UNRESOLVED_TEXT } from './horizontalGridFormatting'
import type { HorizontalGridModel } from './horizontalGridModel'
import {
  horizontalGridOverridePatch,
  horizontalGridRemoveElementPatch,
  horizontalGridRemoveOverridePatch,
  type HorizontalGridOverridePatch,
} from './horizontalGridOverride'
import {
  applyHorizontalGridValidationPreview,
  horizontalGridValidationPreviewKey,
  toggledHorizontalGridValidationPreviewState,
} from './horizontalGridValidationPreview'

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

interface ValidationPreviewState {
  model: HorizontalGridModel
  notice: string
  overrides: ReadonlyMap<string, FieldStateKind>
}

const EMPTY_VALIDATION_PREVIEW_OVERRIDES = new Map<string, FieldStateKind>()

export type InteractiveHorizontalCurationGridProps = Omit<
  HorizontalCurationGridProps,
  'renderCellActions' | 'renderContextCell' | 'renderFieldCell' | 'renderRowActions'
> & { onReviewChanged?: () => void | Promise<void> }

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
  label: string
  record: RetirableRecord
}

interface RemoveRecordTarget {
  label: string
  record: RetirableRecord
}

function retirableRecordKey(envelopeId: string, objectId: string): string {
  return JSON.stringify([envelopeId, objectId])
}

export default function InteractiveHorizontalCurationGrid({
  model,
  onReviewChanged,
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
  const [editingTarget, setEditingTarget] = useState<EditingTarget | null>(null)
  const [overrideTarget, setOverrideTarget] = useState<OverrideTarget | null>(null)
  const [overrideError, setOverrideError] = useState<string | null>(null)
  const [overrideSaving, setOverrideSaving] = useState(false)
  const [evidenceTarget, setEvidenceTarget] = useState<HorizontalGridEvidencePopoverTarget | null>(null)
  const [rowMenuTarget, setRowMenuTarget] = useState<RowMenuTarget | null>(null)
  const [removeTarget, setRemoveTarget] = useState<RemoveRecordTarget | null>(null)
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
  const [validationPreview, setValidationPreview] = useState<ValidationPreviewState>(() => ({
    model,
    notice: '',
    overrides: EMPTY_VALIDATION_PREVIEW_OVERRIDES,
  }))
  const activeValidationPreviewOverrides = validationPreview.model === model
    ? validationPreview.overrides
    : EMPTY_VALIDATION_PREVIEW_OVERRIDES
  const validationPreviewNotice = validationPreview.model === model
    ? validationPreview.notice
    : ''
  const displayedModel = useMemo(
    () => applyHorizontalGridValidationPreview(model, activeValidationPreviewOverrides),
    [activeValidationPreviewOverrides, model],
  )

  const selectCandidate = useCallback((candidateId: string) => {
    if (activeCandidateId !== candidateId) {
      setActiveCandidate(candidateId)
    }
  }, [activeCandidateId, setActiveCandidate])

  const overrideTargets = useMemo(() => {
    if (!overrideTarget) {
      return []
    }
    const row = model.rows.find((item) => item.candidateId === overrideTarget.candidateId)
    const cell = row?.cells.find((item) => item.fieldPath === overrideTarget.fieldPath)
    return cell?.overrideTargets ?? []
  }, [model, overrideTarget])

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
      setOverrideTarget(null)
    } catch (error) {
      // The editor opens (or stays open) on the value with the backend's words.
      setOverrideTarget(target)
      setOverrideError(error instanceof Error ? error.message : String(error))
    } finally {
      setOverrideSaving(false)
    }
  }, [autosave])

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

    return {
      candidate,
      editorPack: getCurationAdapterEditorPack(candidate.adapter_key),
      field,
      unresolvedAssessments: (candidate.validation_summary_projections ?? []).flatMap((summary) =>
        summary.findings.filter((finding) => (finding.field_path === canonicalPath ||
          finding.field_path?.startsWith(`${canonicalPath}[`) || finding.field_path?.startsWith(`${canonicalPath}.`)) &&
          finding.code === 'validation_review.assessment_unresolved' && finding.finding_status === 'open')),
    }
  }, [candidates, editingTarget])

  const renderFieldCell = useCallback((args: HorizontalGridFieldRenderArgs) => {
    const { field } = canonicalFieldForCell(candidates, args)
    return (
      <HorizontalGridFieldCellContent
        active={activeCandidateId === args.row.candidateId}
        cell={args.cell}
        field={field}
        onSelect={() => selectCandidate(args.row.candidateId)}
        state={args.cell.state}
      />
    )
  }, [activeCandidateId, candidates, selectCandidate])

  const renderCellActions = useCallback((args: HorizontalGridFieldRenderArgs) => {
    const { candidate, field } = canonicalFieldForCell(candidates, args)

    return (
      <HorizontalGridCellActions
        cell={args.cell}
        field={field}
        isSaving={autosave.isSaving}
        recordLabel={args.row.contextCell.value.identityLabel}
        onEdit={(editableField) => {
          setEvidenceTarget(null)
          if (args.cell.overrideTargets.length > 0) {
            setOverrideError(null)
            setOverrideTarget({
              candidateId: candidate.candidate_id,
              fieldPath: args.cell.fieldPath,
              fieldLabel: editableField.label,
              openedAt: Date.now(),
            })
            return
          }
          setEditingTarget({
            candidateId: candidate.candidate_id,
            fieldKey: editableField.field_key,
            fieldPath: args.cell.fieldPath,
          })
        }}
        onDetails={(anchorEl) => {
          const navigateEvidence = (
            projection: DomainEnvelopeEvidenceAnchorProjection,
          ) => {
            const command = buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
            if (!command) {
              return
            }
            dispatchEvidenceNavigationCommand(
              command,
              {
                source: 'horizontal-curation-grid',
                candidateId: candidate.candidate_id,
                objectId: projection.object_id,
                fieldKey: field?.field_key ?? null,
                fieldPath: args.cell.fieldPath,
              },
            )
          }
          setEvidenceTarget({
            candidateId: candidate.candidate_id,
            sessionId: candidate.session_id,
            anchorEl,
            canonicalFieldValue: field
              && args.cell.extractorComparison?.outcome !== 'unresolved'
              && args.cell.displayText !== HORIZONTAL_GRID_UNRESOLVED_TEXT
              ? args.cell.displayText
              : null,
            extractorComparison: args.cell.extractorComparison,
            fieldLabel: field?.label ?? args.column.label,
            fieldValue: args.cell.displayText ?? '—',
            onEvidence: navigateEvidence,
            projections: args.cell.evidence,
            resolutionValues: args.cell.resolution?.values ?? [],
            sourceMention: args.row.contextCell.value.identityLabel,
            state: args.cell.state,
            validatorResolved: !args.cell.staleValidation
              && args.cell.validation.statuses.some((status) => status === 'resolved')
              && args.cell.validation.statuses.every((status) => (
                status === 'resolved' || status === 'waived'
              )),
            validationMessages: args.cell.validation.summaries.flatMap((summary) => summary.messages),
          })
          const projection = args.cell.evidence.find(
            (item) => buildNavigationCommandFromEnvelopeEvidenceProjection(item) !== null,
          )
          if (projection) {
            navigateEvidence(projection)
          }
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
        onToggleValidationPreview={(previewField) => {
          const currentState = args.cell.state
          if (currentState === null) {
            return
          }

          const nextState = toggledHorizontalGridValidationPreviewState(currentState)
          setValidationPreview((current) => {
            const overrides = new Map(
              current.model === model
                ? current.overrides
                : EMPTY_VALIDATION_PREVIEW_OVERRIDES,
            )
            overrides.set(
              horizontalGridValidationPreviewKey(candidate.candidate_id, args.cell.fieldPath),
              nextState,
            )
            return {
              model,
              notice: `${previewField.label} marked ${
                nextState === 'resolved' ? 'curator validated' : 'as needing review'
              } for this preview only. No validation was run or saved.`,
              overrides,
            }
          })
        }}
        previewState={args.cell.state}
      />
    )
  }, [autosave, candidates, model, selectCandidate, submitOverride])

  const renderContextCell = useCallback(({ cell, row }: HorizontalGridContextRenderArgs) => (
    <HorizontalGridContextCellContent
      active={activeCandidateId === row.candidateId}
      cell={cell}
      onEvidence={(projection, command, anchorEl) => {
        const navigateEvidence = (
          selectedProjection: DomainEnvelopeEvidenceAnchorProjection,
        ) => {
          const selectedCommand = selectedProjection.anchor_id === projection.anchor_id
            ? command
            : buildNavigationCommandFromEnvelopeEvidenceProjection(selectedProjection)
          if (!selectedCommand) {
            return
          }
          dispatchEvidenceNavigationCommand(
            selectedCommand,
            {
              source: 'horizontal-curation-grid-context',
              candidateId: row.candidateId,
              objectId: selectedProjection.object_id,
              fieldPath: contextEvidenceFieldPath(selectedProjection),
            },
          )
        }
        setEvidenceTarget({
          anchorEl,
          canonicalFieldValue: null,
          extractorComparison: null,
          fieldLabel: contextEvidenceLabel(projection),
          fieldValue: cell.value.identityLabel,
          onEvidence: navigateEvidence,
          projections: [projection],
          resolutionValues: [],
          sourceMention: null,
          state: null,
          validatorResolved: false,
          validationMessages: [],
        })
        if (command) {
          navigateEvidence(projection)
        }
      }}
      onSelect={() => selectCandidate(row.candidateId)}
    />
  ), [activeCandidateId, selectCandidate])

  const renderRowActions = useCallback((row: HorizontalGridModel['rows'][number]) => {
    const { envelopeId, identityLabel, objectId } = row.contextCell.value
    const retirableRecord = envelopeId && objectId
      ? retirableByKey.get(retirableRecordKey(envelopeId, objectId)) ?? null
      : null

    return (
      <Stack
        direction="row"
        spacing={1}
        sx={{ alignItems: 'center', justifyContent: 'center' }}
      >
        <HorizontalGridValidationPreviewRowActions
          onValidate={() => {
            selectCandidate(row.candidateId)
            setValidationPreview((current) => {
              const overrides = new Map(
                current.model === model
                  ? current.overrides
                  : EMPTY_VALIDATION_PREVIEW_OVERRIDES,
              )
              for (const cell of row.cells) {
                if (cell.hasField && cell.state !== null) {
                  overrides.set(
                    horizontalGridValidationPreviewKey(row.candidateId, cell.fieldPath),
                    'resolved',
                  )
                }
              }
              return {
                model,
                notice: `${identityLabel} marked curator validated for this preview only. No validation was run or saved.`,
                overrides,
              }
            })
          }}
          row={row}
        />
        {retirableRecord ? (
          <IconButton
            aria-expanded={
              rowMenuTarget?.record.envelope_id === retirableRecord.envelope_id
              && rowMenuTarget?.record.target_id === retirableRecord.target_id
                ? 'true'
                : undefined
            }
            aria-haspopup="menu"
            aria-label={`More actions for ${identityLabel}`}
            onClick={(event) => {
              event.stopPropagation()
              selectCandidate(row.candidateId)
              setRowMenuTarget({
                anchorEl: event.currentTarget,
                label: identityLabel,
                record: retirableRecord,
              })
            }}
            size="small"
            sx={{ color: 'text.secondary', p: 0.25, position: 'relative', zIndex: 1 }}
            title="More actions"
          >
            <MoreVertIcon fontSize="small" />
          </IconButton>
        ) : null}
      </Stack>
    )
  }, [model, retirableByKey, rowMenuTarget, selectCandidate])

  return (
    <>
      <HorizontalCurationGrid
        {...gridProps}
        model={displayedModel}
        selectedCandidateId={activeCandidateId}
        renderCellActions={renderCellActions}
        renderContextCell={renderContextCell}
        renderFieldCell={renderFieldCell}
        renderRowActions={renderRowActions}
        rowActionsLabel="Validate"
        validationPreviewNotice={validationPreviewNotice}
      />
      <HorizontalGridEvidencePopover
        documentFiles={session.document.files}
        onReviewChanged={onReviewChanged}
        beforeReviewChange={async () => { if (!await autosave.flush()) throw new Error("Save your current edits before requesting validation.") }}
        onClose={() => setEvidenceTarget(null)}
        target={evidenceTarget}
      />
      <HorizontalGridFieldEditorDialog
        autosaveWarning={autosave.warning}
        editorPack={selectedEditor?.editorPack ?? null}
        field={selectedEditor?.field ?? null}
        unresolvedAssessments={selectedEditor?.unresolvedAssessments ?? []}
        isSaving={autosave.isSaving}
        onSave={async (value, confirmUnresolved) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor change requires an editable field')
          }
          const { field } = selectedEditor
          autosave.queueFieldChange({ field_key: field.field_key, value, ...(confirmUnresolved ? { confirm_unresolved: true } : {}) })
          const saved = await autosave.flush()
          if (saved) {
            setEditingTarget(null)
          }
          return saved
        }}
        onClose={() => setEditingTarget(null)}
        onRevert={async (confirmUnresolved) => {
          if (!selectedEditor || selectedEditor.field.read_only) {
            throw new Error('Horizontal grid editor revert requires an editable field')
          }
          const { field } = selectedEditor
          autosave.queueFieldChange({
            field_key: field.field_key,
            revert_to_seed: true,
            ...(confirmUnresolved ? { confirm_unresolved: true } : {}),
          })
          const saved = await autosave.flush()
          if (saved) {
            setEditingTarget(null)
          }
          return saved
        }}
        open={editingTarget !== null}
      />
      {overrideTarget ? (
        <HorizontalGridOverrideEditorDialog
          error={overrideError}
          fieldLabel={overrideTarget.fieldLabel}
          fieldPath={overrideTarget.fieldPath}
          isSaving={overrideSaving}
          key={`${overrideTarget.candidateId}:${overrideTarget.fieldPath}:${overrideTarget.openedAt}`}
          onClose={() => {
            setOverrideTarget(null)
            setOverrideError(null)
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
            const target = rowMenuTarget
            setRowMenuTarget(null)
            setRemoveTarget({ label: target.label, record: target.record })
          }}
          sx={{ color: 'error.main' }}
        >
          Remove record...
        </MenuItem>
      </Menu>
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
