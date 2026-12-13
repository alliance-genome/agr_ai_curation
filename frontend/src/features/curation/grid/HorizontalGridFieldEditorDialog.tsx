import { useEffect, useId, useMemo, useState } from 'react'

import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  IconButton,
  Stack,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import { FieldRow } from '@/features/curation/editor'
import { isArrayOrMultivaluedCurationField } from '@/features/curation/editor/FieldRow'
import type { CurationAdapterEditorPack } from '@/features/curation/adapters'
import type { DomainEnvelopeValidationFindingProjection, CurationDraftField } from '@/features/curation/types'
import {
  CONFLICT_DECISION_REQUIRED_WARNING,
  DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
  ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING,
  type AutosaveFieldConflict,
} from '@/features/curation/workspace/useAutosave'

const REDUNDANT_CONFLICT_WARNINGS = new Set<string>([
  CONFLICT_DECISION_REQUIRED_WARNING,
  DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
  ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING,
])
import StaticOptionPickerDialog, {
  extractStaticFieldOptions,
} from './StaticOptionPickerDialog'

function formatConflictValue(value: unknown): string {
  if (value === null || value === undefined || value === '') {
    return '(empty)'
  }
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return String(value)
  }
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

export interface HorizontalGridFieldEditorDialogProps {
  autosaveWarning: string | null
  fieldConflict?: AutosaveFieldConflict | null
  editorPack: CurationAdapterEditorPack | null
  field: CurationDraftField | null
  recordLabel?: string | null
  unresolvedAssessments: DomainEnvelopeValidationFindingProjection[]
  isSaving: boolean
  onClose: () => void
  onRefreshConflict?: (value: unknown, confirmUnresolved: boolean, revertToSeed: boolean) => Promise<boolean>
  onConfirmConflict?: (value: unknown, confirmUnresolved: boolean, revertToSeed: boolean) => Promise<boolean>
  onDiscardConflict?: () => Promise<boolean>
  onRevert: (confirmUnresolved: boolean) => Promise<boolean>
  onSave: (value: unknown, confirmUnresolved: boolean) => Promise<boolean>
  open: boolean
}

export default function HorizontalGridFieldEditorDialog({
  autosaveWarning,
  fieldConflict = null,
  editorPack,
  field,
  recordLabel = null,
  unresolvedAssessments,
  isSaving,
  onClose,
  onRefreshConflict,
  onConfirmConflict,
  onDiscardConflict,
  onRevert,
  onSave,
  open,
}: HorizontalGridFieldEditorDialogProps) {
  const titleId = useId()
  const hasUnresolvedAssessment = unresolvedAssessments.length > 0
  const staticOptions = useMemo(() => extractStaticFieldOptions(field), [field])
  const hasFieldConflict = Boolean(fieldConflict)
  const conflictLocalValue = fieldConflict?.localValue
  const resolvedFieldValue = hasFieldConflict ? conflictLocalValue : (field?.value ?? null)
  const [draftValue, setDraftValue] = useState<unknown>(resolvedFieldValue)
  const [revertToSeed, setRevertToSeed] = useState(false)
  const isCollectionField = isArrayOrMultivaluedCurationField(field, draftValue)
  const invalidCollectionDraft = Boolean(
    field
    && !revertToSeed
    && isCollectionField
    && (draftValue === null ? field.required : !Array.isArray(draftValue)),
  )

  useEffect(() => {
    if (!open || !field) {
      return
    }
    setDraftValue(hasFieldConflict ? conflictLocalValue : field.value)
    setRevertToSeed(false)
  }, [conflictLocalValue, field, hasFieldConflict, open])

  const conflictMessage = fieldConflict
    ? fieldConflict.needsRefresh
      ? 'This field changed on the server, but the latest server value could not be loaded yet. Retry refresh to review it before keeping or discarding your edit.'
      : `Another edit changed this field on the server to "${formatConflictValue(fieldConflict.serverValue)}". Choose Keep my value to overwrite it or Discard my edit to keep the server value.`
    : null

  const conflictSaveLabel = fieldConflict
    ? fieldConflict.needsRefresh
      ? 'Retry refresh'
      : 'Keep my value'
    : undefined

  const secondaryWarning =
    conflictMessage && autosaveWarning && !REDUNDANT_CONFLICT_WARNINGS.has(autosaveWarning)
      ? autosaveWarning
      : !conflictMessage
        ? autosaveWarning
        : null

  const conflictPrimaryAction = fieldConflict
    ? fieldConflict.needsRefresh
      ? onRefreshConflict
      : onConfirmConflict
    : undefined

  if (field && staticOptions) {
    return (
      <StaticOptionPickerDialog
        autosaveWarning={secondaryWarning}
        currentValue={fieldConflict ? fieldConflict.localValue : field.value}
        dirty={field.dirty}
        extraFooterAction={fieldConflict && onDiscardConflict ? (
          <Button
            color="warning"
            disabled={isSaving}
            onClick={() => {
              void onDiscardConflict()
            }}
            size="small"
            sx={{ fontSize: '0.75rem', textTransform: 'none', minWidth: 0, px: 0.75, flexShrink: 0 }}
            type="button"
            variant="text"
          >
            Discard my edit
          </Button>
        ) : null}
        fieldKey={field.field_key}
        fieldLabel={field.label}
        isSaving={isSaving}
        onClose={onClose}
        onRevert={fieldConflict && conflictPrimaryAction
          ? (confirmUnresolved) => conflictPrimaryAction(field.seed_value, confirmUnresolved, true)
          : onRevert}
        onSave={fieldConflict && conflictPrimaryAction
          ? (value, confirmUnresolved) => conflictPrimaryAction(value, confirmUnresolved, false)
          : (value, confirmUnresolved) => onSave(value, confirmUnresolved)}
        open={open}
        options={staticOptions}
        recordLabel={recordLabel}
        saveLabel={conflictSaveLabel}
        seedValue={field.seed_value}
        unresolvedAssessments={unresolvedAssessments}
        warningBanner={conflictMessage}
      />
    )
  }

  return (
    <Dialog
      aria-labelledby={titleId}
      fullWidth
      maxWidth={false}
      onClose={onClose}
      open={open && field !== null}
      slotProps={{
        backdrop: {
          sx: (theme) => ({
            backgroundColor: theme.palette.mode === 'light'
              ? 'rgba(6, 31, 57, 0.42)'
              : alpha(theme.palette.common.black, 0.68),
          }),
        },

        paper: {
          sx: (theme) => ({
            width: 'min(460px, calc(100vw - 32px))',
            m: 2,
            border: `1px solid ${theme.palette.mode === 'light' ? theme.palette.grey[400] : alpha(theme.palette.common.white, 0.28)}`,
            borderRadius: '8px',
            backgroundImage: 'none',
            boxShadow: theme.palette.mode === 'light'
              ? '0 20px 70px rgba(5, 31, 57, 0.30)'
              : '0 20px 70px rgba(0, 0, 0, 0.62)',
          }),
        }
      }}>
      <Box sx={{ p: '20px 20px 0' }}>
        <Stack
          direction="row"
          spacing="12px"
          sx={{
            alignItems: "flex-start",
            justifyContent: "space-between"
          }}>
          <Box>
            <Typography
              sx={{
                color: "text.secondary",
                display: "block",
                fontSize: 9,
                fontWeight: 770,
                letterSpacing: '0.08em',
                mb: '3px',
                textTransform: 'uppercase'
              }}>
              Edit curation value
            </Typography>
            <Typography id={titleId} sx={{ fontSize: 15, fontWeight: 700, lineHeight: 1.25 }}>
              {field ? `Edit ${field.label}` : 'Edit field'}
            </Typography>
          </Box>
          <IconButton aria-label="Close edit dialog" onClick={onClose} size="small" sx={{ height: 28, width: 28 }}>
            <CloseRoundedIcon sx={{ fontSize: 19 }} />
          </IconButton>
        </Stack>
      </Box>
      <DialogContent
        sx={{
          p: '20px 20px 0 !important',
          '& [data-testid^="field-row-"]': {
            gridTemplateColumns: '1fr',
            rowGap: '6px',
          },
          '& .MuiInputBase-root': {
            minHeight: 42,
            borderRadius: '5px',
          },
        }}
      >
        {conflictMessage ? (
          <Alert data-testid="field-editor-conflict-alert" severity="warning" sx={{ mb: secondaryWarning ? 1 : 2 }}>
            {conflictMessage}
          </Alert>
        ) : null}
        {secondaryWarning ? (
          <Alert severity="warning" sx={{ mb: 2 }}>
            {secondaryWarning}
          </Alert>
        ) : null}
        {unresolvedAssessments.map((finding) => (
          <Alert key={finding.finding_id} severity="warning" sx={{ mb: 1 }}>
            {finding.field_path}: {finding.message}
          </Alert>
        ))}
        {field ? (
          <Stack spacing={0}>
            <FieldRow
              field={field}
              onChange={(value) => {
                setDraftValue(value)
                setRevertToSeed(false)
              }}
              renderInput={editorPack?.renderFieldInput}
              value={draftValue}
            />
            {invalidCollectionDraft ? (
              <Alert severity="warning" sx={{ mt: 1, mb: 1, py: 0.25, fontSize: '0.75rem' }}>
                Enter a valid JSON array (for example, [&ldquo;value&rdquo;])
                {field.required ? '.' : ' or leave blank to clear.'}
              </Alert>
            ) : null}
            <Typography
              sx={{
                color: "text.secondary",
                fontSize: 10,
                lineHeight: 1.4,
                m: '7px 0 20px'
              }}>
              {fieldConflict
                ? fieldConflict.needsRefresh
                  ? 'Cancel keeps your unsaved edit held back until you refresh or discard it.'
                  : 'Keep my value saves your edit over the server value. Discard my edit reverts to the server value. Cancel closes without sending or discarding.'
                : hasUnresolvedAssessment
                  ? 'Save and confirm records your decision on the listed uncertainties in this field, even if you keep the values unchanged.'
                  : 'Save value applies this edit to the curation draft.'}
              {!fieldConflict && field.dirty ? ' You can also restore the extracted value before saving.' : ''}
            </Typography>
            {field.dirty ? (
              <Button
                disabled={isSaving}
                onClick={() => {
                  setDraftValue(field.seed_value)
                  setRevertToSeed(true)
                }}
                size="small"
                sx={{ alignSelf: 'flex-start', mb: 1, textTransform: 'none' }}
                type="button"
                variant="text"
              >
                Restore extracted value
              </Button>
            ) : null}
          </Stack>
        ) : null}
      </DialogContent>
      <DialogActions sx={{ gap: 1, p: '0 20px 20px' }}>
        {fieldConflict && onDiscardConflict ? (
          <Button
            color="warning"
            disabled={isSaving}
            onClick={() => {
              void onDiscardConflict()
            }}
            sx={{ mr: 'auto', textTransform: 'none' }}
            variant="outlined"
          >
            Discard my edit
          </Button>
        ) : null}
        <Button
          disabled={isSaving}
          onClick={onClose}
          sx={(theme) => ({
            borderColor: theme.palette.divider,
            color: 'text.primary',
            '&:hover': {
              borderColor: theme.palette.text.secondary,
              backgroundColor: theme.palette.action.hover,
            },
          })}
          variant="outlined"
        >
          Cancel
        </Button>
        <Button
          color="primary"
          disabled={isSaving || !field || invalidCollectionDraft}
          onClick={() => {
            if (fieldConflict && conflictPrimaryAction) {
              void conflictPrimaryAction(draftValue, hasUnresolvedAssessment, revertToSeed)
              return
            }
            void (revertToSeed ? onRevert(hasUnresolvedAssessment) : onSave(draftValue, hasUnresolvedAssessment))
          }}
          variant="contained"
        >
          {conflictSaveLabel ?? (hasUnresolvedAssessment ? 'Save and confirm' : 'Save value')}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
