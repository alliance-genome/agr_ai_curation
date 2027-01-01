import { useId, useState } from 'react'

import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import type {
  DomainEnvelopeReviewResolvedValue,
  ValidationCandidateMatch,
} from '@/features/curation/types'
import CandidateMatchList from './CandidateMatchList'
import {
  horizontalGridIdentityKeyLabel,
  horizontalGridIdentityKeyRequired,
  horizontalGridIdentityKeys,
  horizontalGridOverrideChanged,
  horizontalGridOverrideIdentity,
  horizontalGridOverrideProblem,
  horizontalGridOverrideTargetName,
  horizontalGridOverrideTargetSummary,
  horizontalGridRemovableElement,
  type HorizontalGridOverrideIdentity,
} from './horizontalGridOverride'

export interface HorizontalGridOverrideEditorDialogProps {
  // A rejected save (the backend's own words), shown inline; the editor stays open.
  error: string | null
  // The cell's own field path; values below it are named from their path.
  fieldPath: string
  fieldLabel: string
  isSaving: boolean
  onClose: () => void
  onRemove: (value: DomainEnvelopeReviewResolvedValue) => void
  // Removes one element from a list of validated values.
  onRemoveElement: (value: DomainEnvelopeReviewResolvedValue) => void
  onSave: (value: DomainEnvelopeReviewResolvedValue, identity: HorizontalGridOverrideIdentity) => void
  onSelectValue: () => void
  open: boolean
  // The values this cell can override: one, or each element of a list. They
  // come from the current review row, so a refresh updates their stored state.
  targets: readonly DomainEnvelopeReviewResolvedValue[]
  candidateMatches?: readonly ValidationCandidateMatch[]
  // Optional server-declared CV / typeahead picker paths sharing this composite cell
  // (e.g. condition_relations[0].condition_relation_type alongside condition_class).
  cvPickerPaths?: readonly string[]
  typeaheadPickerPaths?: readonly string[]
  cvResolutionValues?: readonly DomainEnvelopeReviewResolvedValue[]
  onOpenCvPicker?: (pickerPath: string) => void
  onOpenTypeaheadPicker?: (pickerPath: string) => void
}

function targetLabel(fieldPath: string, fieldLabel: string, value: DomainEnvelopeReviewResolvedValue): string {
  const name = horizontalGridOverrideTargetName(fieldPath, value) ?? fieldLabel
  return `${name}: ${horizontalGridOverrideTargetSummary(value)}`
}

function cvPickerTargetLabel(
  fieldPath: string,
  fieldLabel: string,
  pickerPath: string,
  resolutionValues: readonly DomainEnvelopeReviewResolvedValue[],
  kindLabel: string = 'vocabulary',
): string {
  const matched = resolutionValues.find((item) => item.value_path === pickerPath)
  if (matched) {
    return `${targetLabel(fieldPath, fieldLabel, matched)} (${kindLabel})`
  }
  const relative = pickerPath.startsWith(fieldPath)
    ? pickerPath.slice(fieldPath.length).replace(/^\./, '')
    : pickerPath
  return `${relative || fieldLabel} (${kindLabel})`
}

/**
 * A curator validation override: the curator sets every identity key of one
 * value together, in one save (the identifier, the name, and any key only a
 * validator fills, such as a taxon). The paper wording, the validator's result
 * and its words stay as they are, for reference. A list cell picks the element
 * to override first.
 */
export default function HorizontalGridOverrideEditorDialog({
  error,
  fieldPath,
  fieldLabel,
  isSaving,
  onClose,
  onRemove,
  onRemoveElement,
  onSave,
  onSelectValue,
  open,
  targets,
  candidateMatches = [],
  cvPickerPaths = [],
  typeaheadPickerPaths = [],
  cvResolutionValues = [],
  onOpenCvPicker,
  onOpenTypeaheadPicker,
}: HorizontalGridOverrideEditorDialogProps) {
  const titleId = useId()
  const [selectedPath, setSelectedPath] = useState(
    targets[0]?.value_path ?? cvPickerPaths[0] ?? typeaheadPickerPaths[0] ?? '',
  )
  // The curator's entries per value, kept across element switches and refreshes.
  const [entries, setEntries] = useState<Record<string, HorizontalGridOverrideIdentity>>({})
  const [problem, setProblem] = useState<string | null>(null)
  // Removing a list element cannot be undone here, so it asks once more — bound
  // to the exact path and stored item so a refresh cannot transfer confirmation.
  const [confirmingRemovalKey, setConfirmingRemovalKey] = useState<string | null>(null)

  const effectiveSelectedPath = (
    cvPickerPaths.includes(selectedPath)
    || typeaheadPickerPaths.includes(selectedPath)
    || targets.some((target) => target.value_path === selectedPath)
  )
    ? selectedPath
    : targets[0]?.value_path ?? cvPickerPaths[0] ?? typeaheadPickerPaths[0] ?? ''

  const selectedCvPickerPath = cvPickerPaths.includes(effectiveSelectedPath) ? effectiveSelectedPath : null
  const selectedTypeaheadPickerPath = !selectedCvPickerPath && typeaheadPickerPaths.includes(effectiveSelectedPath)
    ? effectiveSelectedPath
    : null
  const value = selectedCvPickerPath || selectedTypeaheadPickerPath
    ? null
    : targets.find((target) => target.value_path === effectiveSelectedPath) ?? null
  const removalBindingKey = value
    ? JSON.stringify([value.value_path, value.stored_identity ?? null, value.stored_value ?? null])
    : null
  const confirmingRemoval = removalBindingKey !== null && confirmingRemovalKey === removalBindingKey
  const totalChoices = targets.length + cvPickerPaths.length + typeaheadPickerPaths.length
  const identity = value ? entries[value.value_path] ?? horizontalGridOverrideIdentity(value) : {}
  const shownError = problem ?? error
  // Saving an unresolved value's identity as it stands vouches for it (e.g. a
  // legacy value's stored identity); a resolved value unchanged has nothing to save.
  const unchanged = value ? !horizontalGridOverrideChanged(value, identity) : true
  const accepting = Boolean(value && unchanged && value.resolution_state === 'unresolved')

  return (
    <Dialog
      aria-labelledby={titleId}
      fullWidth
      maxWidth={false}
      onClose={onClose}
      open={open && (value !== null || selectedCvPickerPath !== null || selectedTypeaheadPickerPath !== null)}
      slotProps={{ paper: {
        sx: (theme) => ({
          width: candidateMatches.length > 0
            ? 'min(540px, calc(100vw - 32px))'
            : 'min(480px, calc(100vw - 32px))',
          m: 2,
          border: `1px solid ${theme.palette.mode === 'light' ? theme.palette.grey[400] : alpha(theme.palette.common.white, 0.28)}`,
          borderRadius: '8px',
          backgroundImage: 'none',
        }),
      } }}
    >
      <Box sx={{ p: '20px 20px 0' }}>
        <Stack direction="row" spacing="12px" sx={{ alignItems: 'flex-start', justifyContent: 'space-between' }}>
          <Box>
            <Typography
              sx={{ color: 'text.secondary', display: 'block', fontSize: 9, fontWeight: 770, letterSpacing: '0.08em', mb: '3px', textTransform: 'uppercase' }}
            >
              Curator override
            </Typography>
            <Typography id={titleId} sx={{ fontSize: 15, fontWeight: 700, lineHeight: 1.25 }}>
              {`Set ${fieldLabel} by curator override`}
            </Typography>
          </Box>
          <IconButton aria-label="Close override editor" onClick={onClose} size="small" sx={{ height: 28, width: 28 }}>
            <CloseRoundedIcon sx={{ fontSize: 19 }} />
          </IconButton>
        </Stack>
      </Box>
      <DialogContent sx={{ p: '16px 20px 0 !important' }}>
        {value || selectedCvPickerPath || selectedTypeaheadPickerPath ? (
          <Stack spacing="12px">
            {totalChoices > 1 ? (
              <TextField
                disabled={isSaving}
                label="Value to override"
                onChange={(event) => {
                  setSelectedPath(event.target.value)
                  setProblem(null)
                  setConfirmingRemovalKey(null)
                  onSelectValue()
                }}
                select
                size="small"
                value={selectedCvPickerPath ?? selectedTypeaheadPickerPath ?? value?.value_path ?? ''}
              >
                {targets.map((target) => (
                  <MenuItem key={target.value_path} value={target.value_path}>
                    {targetLabel(fieldPath, fieldLabel, target)}
                  </MenuItem>
                ))}
                {cvPickerPaths.map((pickerPath) => (
                  <MenuItem key={pickerPath} value={pickerPath}>
                    {cvPickerTargetLabel(fieldPath, fieldLabel, pickerPath, cvResolutionValues, 'vocabulary')}
                  </MenuItem>
                ))}
                {typeaheadPickerPaths.map((pickerPath) => (
                  <MenuItem key={pickerPath} value={pickerPath}>
                    {cvPickerTargetLabel(fieldPath, fieldLabel, pickerPath, cvResolutionValues, 'ontology lookup')}
                  </MenuItem>
                ))}
              </TextField>
            ) : null}
            {selectedCvPickerPath ? (
              <Stack spacing={1.25} sx={{ py: 1 }}>
                <Typography sx={{ fontSize: 13, color: 'text.secondary' }}>
                  This field uses a controlled vocabulary. Choose a validated term from the allowed vocabulary list.
                </Typography>
                {onOpenCvPicker ? (
                  <Button
                    disabled={isSaving}
                    onClick={() => onOpenCvPicker(selectedCvPickerPath)}
                    size="small"
                    sx={{ alignSelf: 'flex-start', textTransform: 'none' }}
                    variant="contained"
                  >
                    Choose from allowed vocabulary…
                  </Button>
                ) : null}
              </Stack>
            ) : null}
            {selectedTypeaheadPickerPath ? (
              <Stack spacing={1.25} sx={{ py: 1 }}>
                <Typography sx={{ fontSize: 13, color: 'text.secondary' }}>
                  This field uses live ontology lookup. Search and select a verified ontology term.
                </Typography>
                {onOpenTypeaheadPicker ? (
                  <Button
                    disabled={isSaving}
                    onClick={() => onOpenTypeaheadPicker(selectedTypeaheadPickerPath)}
                    size="small"
                    sx={{ alignSelf: 'flex-start', textTransform: 'none' }}
                    variant="contained"
                  >
                    Search live ontology…
                  </Button>
                ) : null}
              </Stack>
            ) : null}
            {value ? (
              <>
            <Box>
              {value.mention ? (
                <Typography sx={{ fontSize: 12 }}>
                  <Box component="span" sx={{ fontWeight: 700 }}>Paper wording: </Box>
                  {value.mention}
                </Typography>
              ) : null}
              <Typography sx={{ fontSize: 12 }}>
                <Box component="span" sx={{ fontWeight: 700 }}>Lookup result: </Box>
                {value.lookup_result}
              </Typography>
              {value.validator_explanation ? (
                <Typography color="text.secondary" sx={{ fontSize: 12 }}>
                  <Box component="span" sx={{ fontWeight: 700 }}>Validator explanation: </Box>
                  {value.validator_explanation}
                </Typography>
              ) : null}
              {value.validator_curator_message ? (
                <Typography color="text.secondary" sx={{ fontSize: 12 }}>
                  <Box component="span" sx={{ fontWeight: 700 }}>Validator message: </Box>
                  {value.validator_curator_message}
                </Typography>
              ) : null}
            </Box>
            {candidateMatches.length > 0 ? (
              <CandidateMatchList
                candidates={candidateMatches}
                disabled={isSaving}
                key={value.value_path}
                onSelectCandidate={(candidate) => {
                  const nextIdentity: HorizontalGridOverrideIdentity = { ...identity }
                  if (value.id_key) {
                    nextIdentity[value.id_key] = candidate.identifier ?? ''
                  }
                  if (value.label_key) {
                    nextIdentity[value.label_key] = candidate.label ?? ''
                  }
                  setEntries((current) => ({
                    ...current,
                    [value.value_path]: nextIdentity,
                  }))
                  setProblem(null)
                }}
                selectedIdentifier={value.id_key ? (identity[value.id_key] ?? null) : null}
                selectedLabel={value.label_key ? (identity[value.label_key] ?? null) : null}
                variant={
                  targets.length === 1 && cvPickerPaths.length === 0 && typeaheadPickerPaths.length === 0
                    ? 'selectable'
                    : 'readonly'
                }
              />
            ) : null}
            {shownError ? (
              <Alert data-testid="horizontal-grid-override-error" severity="error">
                {shownError}
              </Alert>
            ) : null}
            {horizontalGridIdentityKeys(value).map((key) => (
              <TextField
                helperText={horizontalGridIdentityKeyRequired(value, key) ? undefined : 'Optional'}
                key={key}
                label={horizontalGridIdentityKeyLabel(value, key)}
                onChange={(event) => {
                  setEntries((current) => ({
                    ...current,
                    [value.value_path]: { ...identity, [key]: event.target.value },
                  }))
                  setProblem(null)
                }}
                required={horizontalGridIdentityKeyRequired(value, key)}
                size="small"
                value={identity[key] ?? ''}
              />
            ))}
            <Typography color="text.secondary" sx={{ fontSize: 10, lineHeight: 1.4 }}>
              {accepting
                ? 'Accepting keeps this identity as it stands and sets it by curator override: '
                : 'Saving sets this value by curator override: '}
              it counts as validated. If you choose Revalidate record or Revalidate all
              records, an accepted answer may replace it. Edits made after that request
              remain protected.
              {value.curator_override ? ' Removing the override returns the value to unresolved.' : ''}
            </Typography>
              </>
            ) : null}
          </Stack>
        ) : null}
      </DialogContent>
      <DialogActions sx={{ gap: '8px', p: '16px 20px 20px' }}>
        {value && horizontalGridRemovableElement(value) ? (
          <Button
            color="error"
            disabled={isSaving}
            onClick={() => {
              if (confirmingRemoval) {
                setConfirmingRemovalKey(null)
                onRemoveElement(value)
                return
              }
              setConfirmingRemovalKey(removalBindingKey)
            }}
            variant="text"
          >
            {confirmingRemoval ? 'Confirm removal from the list' : 'Remove from the list'}
          </Button>
        ) : null}
        {value?.curator_override ? (
          <Button
            color="warning"
            disabled={isSaving}
            onClick={() => onRemove(value)}
            sx={{ mr: 'auto' }}
            variant="text"
          >
            Remove override
          </Button>
        ) : null}
        <Button disabled={isSaving} onClick={onClose} variant="outlined">
          Cancel
        </Button>
        <Button
          disabled={isSaving || !value || (unchanged && !accepting)}
          onClick={() => {
            if (!value) {
              return
            }
            const incomplete = horizontalGridOverrideProblem(value, identity)
            if (incomplete) {
              setProblem(incomplete)
              return
            }
            onSave(value, identity)
          }}
          variant="contained"
        >
          {accepting ? 'Accept this identity' : 'Save override'}
        </Button>
      </DialogActions>
    </Dialog>
  )
}
