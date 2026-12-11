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
import StaticOptionPickerDialog, {
  extractStaticFieldOptions,
} from './StaticOptionPickerDialog'

export interface HorizontalGridFieldEditorDialogProps {
  autosaveWarning: string | null
  editorPack: CurationAdapterEditorPack | null
  field: CurationDraftField | null
  recordLabel?: string | null
  unresolvedAssessments: DomainEnvelopeValidationFindingProjection[]
  isSaving: boolean
  onClose: () => void
  onRevert: (confirmUnresolved: boolean) => Promise<boolean>
  onSave: (value: unknown, confirmUnresolved: boolean) => Promise<boolean>
  open: boolean
}

export default function HorizontalGridFieldEditorDialog({
  autosaveWarning,
  editorPack,
  field,
  recordLabel = null,
  unresolvedAssessments,
  isSaving,
  onClose,
  onRevert,
  onSave,
  open,
}: HorizontalGridFieldEditorDialogProps) {
  const titleId = useId()
  const hasUnresolvedAssessment = unresolvedAssessments.length > 0
  const staticOptions = useMemo(() => extractStaticFieldOptions(field), [field])
  const [draftValue, setDraftValue] = useState<unknown>(field?.value ?? null)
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
    setDraftValue(field.value)
    setRevertToSeed(false)
  }, [field, open])

  if (field && staticOptions) {
    return (
      <StaticOptionPickerDialog
        autosaveWarning={autosaveWarning}
        currentValue={field.value}
        dirty={field.dirty}
        fieldKey={field.field_key}
        fieldLabel={field.label}
        isSaving={isSaving}
        onClose={onClose}
        onRevert={onRevert}
        onSave={(value, confirmUnresolved) => onSave(value, confirmUnresolved)}
        open={open}
        options={staticOptions}
        recordLabel={recordLabel}
        seedValue={field.seed_value}
        unresolvedAssessments={unresolvedAssessments}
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
        {autosaveWarning ? (
          <Alert severity="warning" sx={{ mb: 2 }}>
            {autosaveWarning}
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
              {hasUnresolvedAssessment
                ? 'Save and confirm records your decision on the listed uncertainties in this field, even if you keep the values unchanged.'
                : 'Save value applies this edit to the curation draft.'}
              {field.dirty ? ' You can also restore the extracted value before saving.' : ''}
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
            void (revertToSeed ? onRevert(hasUnresolvedAssessment) : onSave(draftValue, hasUnresolvedAssessment))
          }}
          variant="contained"
        >
          {hasUnresolvedAssessment ? 'Save and confirm' : 'Save value'}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
