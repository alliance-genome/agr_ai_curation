import type { ReactNode } from 'react'

import {
  Box,
  MenuItem,
  TextField,
  Typography,
} from '@mui/material'
import { alpha, type SxProps, type Theme } from '@mui/material/styles'

import type { CurationDraftField } from '../types'
import {
  areDraftFieldValuesEqual,
  resolveEnvelopeFieldPath,
} from '../workspace/workspaceState'
import {
  ChipFieldValue,
  CurieChipFieldValue,
  DivergenceFieldValue,
  EvidenceLocatorFieldValue,
  formatValueWithLabels,
  resolveRenderAs,
  resolveValueLabelsFromMetadata,
  SubTableFieldValue,
} from './fieldRenderers'

const NON_SCALAR_FIELD_TYPES = new Set(['array', 'object', 'json'])

export function isArrayOrMultivaluedCurationField(
  field: CurationDraftField | null,
  value?: unknown,
): boolean {
  if (!field) {
    return false
  }
  if (field.field_type === 'array' || Array.isArray(field.value) || Array.isArray(value)) {
    return true
  }
  const nestedMeta = field.metadata?.field_metadata
  return Boolean(
    nestedMeta
    && typeof nestedMeta === 'object'
    && !Array.isArray(nestedMeta)
    && (nestedMeta as Record<string, unknown>).multivalued === true,
  )
}

export function isNonScalarCurationField(
  field: CurationDraftField | null,
  value?: unknown,
): boolean {
  if (!field) {
    return false
  }
  if (field.field_type && NON_SCALAR_FIELD_TYPES.has(field.field_type)) {
    return true
  }
  return isArrayOrMultivaluedCurationField(field, value)
}

const fieldInputSx: SxProps<Theme> = (theme) => ({
  '& .MuiOutlinedInput-root': {
    backgroundColor: theme.palette.mode === 'dark'
      ? alpha(theme.palette.common.black, 0.28)
      : theme.palette.background.paper,
    borderRadius: 1,
    color: theme.palette.text.primary,
    transition: 'background-color 160ms ease, border-color 160ms ease',
    '& fieldset': {
      borderColor: theme.palette.divider,
    },
    '&:hover fieldset': {
      borderColor: alpha(theme.palette.primary.main, 0.5),
    },
    '&.Mui-focused fieldset': {
      borderColor: theme.palette.primary.main,
    },
    '&.Mui-disabled': {
      backgroundColor: theme.palette.action.disabledBackground,
    },
  },
  '& .MuiOutlinedInput-input': {
    paddingTop: '6px',
    paddingBottom: '6px',
  },
  '& .MuiInputBase-input': {
    fontSize: '0.84rem',
  },
  '& .MuiInputBase-input.Mui-disabled': {
    WebkitTextFillColor: theme.palette.action.disabled,
  },
})

interface ResolvedFieldOption {
  key: string
  label: string
  value: unknown
}

export interface FieldRowInputProps {
  ariaLabel: string
  disabled: boolean
  field: CurationDraftField
  inputId: string
  onChange: (value: unknown) => void
  value: unknown
}

export interface FieldRowProps {
  field: CurationDraftField
  value?: unknown
  validationSlot?: ReactNode
  evidenceSlot?: ReactNode
  revertSlot?: ReactNode
  labelSubtitleSlot?: ReactNode
  renderInput?: (props: FieldRowInputProps) => ReactNode
  onChange: (value: unknown) => void
}

function normalizeFieldTextValue(value: unknown): string {
  if (value === null || value === undefined) {
    return ''
  }

  if (typeof value === 'string') {
    return value
  }

  if (
    typeof value === 'number'
    || typeof value === 'boolean'
  ) {
    return String(value)
  }

  return JSON.stringify(value, null, 2)
}

function renderNotesValue(value: unknown): ReactNode {
  if (Array.isArray(value)) {
    const notes = value
      .map((item) => normalizeFieldTextValue(item).trim())
      .filter((item) => item.length > 0)

    if (notes.length === 0) {
      return null
    }

    return (
      <Box
        component="ul"
        sx={{
          m: 0,
          pl: 2.25,
        }}
      >
        {notes.map((note, index) => (
          <Typography
            component="li"
            key={`${index}-${note}`}
            variant="body2"
            sx={{
              color: "text.secondary",
              mb: index === notes.length - 1 ? 0 : 0.45,
              whiteSpace: 'normal',
              wordBreak: 'break-word'
            }}>
            {note}
          </Typography>
        ))}
      </Box>
    );
  }

  return (
    <Typography
      variant="body2"
      sx={{
        color: "text.secondary",
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word'
      }}>
      {normalizeFieldTextValue(value)}
    </Typography>
  );
}

function resolvePlaceholder(field: CurationDraftField): string | undefined {
  const placeholder = field.metadata.placeholder
  return typeof placeholder === 'string' && placeholder.length > 0
    ? placeholder
    : undefined
}

function resolveFieldOptions(
  field: CurationDraftField,
  currentValue: unknown,
): ResolvedFieldOption[] {
  if (field.field_type === 'boolean') {
    const options: ResolvedFieldOption[] = []
    const valueLabels = resolveValueLabelsFromMetadata(field.metadata)

    if (!field.required || currentValue === null || currentValue === undefined) {
      options.push({
        key: 'unset',
        label: 'Unset',
        value: null,
      })
    }

    const declaredOrder = valueLabels
      ? Object.keys(valueLabels).filter((key): key is 'true' | 'false' => key === 'true' || key === 'false')
      : []
    const booleanOrder: Array<'true' | 'false'> = [...declaredOrder]
    for (const key of ['true', 'false'] as const) {
      if (!booleanOrder.includes(key)) {
        booleanOrder.push(key)
      }
    }

    for (const key of booleanOrder) {
      options.push({
        key,
        label: valueLabels?.[key] ?? (key === 'true' ? 'True' : 'False'),
        value: key === 'true',
      })
    }

    return options
  }

  const rawOptions = field.metadata.options
  if (!Array.isArray(rawOptions) || rawOptions.length === 0) {
    return []
  }

  return rawOptions.map((option, index) => {
    if (
      option !== null
      && typeof option === 'object'
      && !Array.isArray(option)
      && 'value' in option
    ) {
      const label = typeof option.label === 'string'
        ? option.label
        : normalizeFieldTextValue(option.value)

      return {
        key: `option-${index}`,
        label,
        value: option.value,
      }
    }

    return {
      key: `option-${index}`,
      label: normalizeFieldTextValue(option),
      value: option,
    }
  })
}

function renderDefaultInput({
  ariaLabel,
  disabled,
  field,
  inputId,
  onChange,
  value,
}: FieldRowInputProps): ReactNode {
  const renderAs = resolveRenderAs(field)
  const useReadOnlyPresentation = disabled
  const valueLabels = resolveValueLabelsFromMetadata(field.metadata)
  const readOnlyValue = useReadOnlyPresentation
    ? (formatValueWithLabels(value, valueLabels) ?? value)
    : value

  if (useReadOnlyPresentation && renderAs === 'chip') {
    return <ChipFieldValue value={readOnlyValue} />
  }

  if (useReadOnlyPresentation && (renderAs === 'curie-chip' || renderAs === 'term-chip')) {
    return <CurieChipFieldValue value={readOnlyValue} />
  }

  if (useReadOnlyPresentation && renderAs === 'sub-table') {
    return <SubTableFieldValue value={value} />
  }

  if (useReadOnlyPresentation && renderAs === 'evidence-locator') {
    return <EvidenceLocatorFieldValue value={value} />
  }

  if (useReadOnlyPresentation && renderAs === 'notes') {
    return renderNotesValue(readOnlyValue)
  }

  const placeholder = resolvePlaceholder(field)

  if (isNonScalarCurationField(field, value)) {
    return (
      <TextField
        data-testid={`field-input-${field.field_key}`}
        disabled={disabled}
        fullWidth
        id={inputId}
        minRows={3}
        multiline
        onChange={(event) => {
          const nextValue = event.target.value

          if (nextValue.trim().length === 0) {
            onChange(null)
            return
          }

          try {
            onChange(JSON.parse(nextValue))
          } catch {
            onChange(nextValue)
          }
        }}
        placeholder={placeholder}
        size="small"
        sx={fieldInputSx}
        value={normalizeFieldTextValue(value)}
        slotProps={{
          htmlInput: { 'aria-label': ariaLabel }
        }}
      />
    );
  }

  const options = resolveFieldOptions(field, value)

  if (options.length > 0) {
    const selectedKey =
      options.find((option) => areDraftFieldValuesEqual(option.value, value ?? null))?.key ?? ''

    return (
      <TextField
        data-testid={`field-input-${field.field_key}`}
        disabled={disabled}
        fullWidth
        id={inputId}
        onChange={(event) => {
          const nextOption = options.find((option) => option.key === event.target.value)
          onChange(nextOption?.value ?? null)
        }}
        select
        size="small"
        sx={fieldInputSx}
        value={selectedKey}
        slotProps={{
          htmlInput: { 'aria-label': ariaLabel }
        }}
      >
        {options.map((option) => (
          <MenuItem key={option.key} value={option.key}>
            {option.label}
          </MenuItem>
        ))}
      </TextField>
    );
  }

  if (field.field_type === 'number' || field.field_type === 'integer') {
    const integerField = field.field_type === 'integer'

    return (
      <TextField
        data-testid={`field-input-${field.field_key}`}
        disabled={disabled}
        fullWidth
        id={inputId}
        onChange={(event) => {
          const nextValue = event.target.value

          if (nextValue.length === 0) {
            onChange(null)
            return
          }

          const parsedValue = Number(nextValue)
          if (!Number.isFinite(parsedValue)) {
            onChange(nextValue)
            return
          }

          if (integerField && !Number.isInteger(parsedValue)) {
            onChange(nextValue)
            return
          }

          onChange(parsedValue)
        }}
        placeholder={placeholder}
        size="small"
        sx={fieldInputSx}
        type="number"
        value={normalizeFieldTextValue(value)}
        slotProps={{
          htmlInput: {
            'aria-label': ariaLabel,
            inputMode: integerField ? 'numeric' : 'decimal',
            step: integerField ? 1 : 'any',
          }
        }}
      />
    );
  }

  const defaultInput = (
    <TextField
      data-testid={`field-input-${field.field_key}`}
      disabled={disabled}
      fullWidth
      id={inputId}
      onChange={(event) => onChange(event.target.value)}
      placeholder={placeholder}
      size="small"
      sx={fieldInputSx}
      value={normalizeFieldTextValue(readOnlyValue)}
      slotProps={{
        htmlInput: {
          'aria-label': ariaLabel,
          readOnly: field.read_only,
        }
      }}
    />
  )

  if (renderAs === 'divergence') {
    return (
      <>
        {defaultInput}
        <DivergenceFieldValue proposedValue={field.seed_value} value={value} />
      </>
    )
  }

  return defaultInput
}

export default function FieldRow({
  field,
  value,
  validationSlot,
  evidenceSlot,
  revertSlot,
  labelSubtitleSlot,
  renderInput,
  onChange,
}: FieldRowProps) {
  const resolvedValue = value ?? null
  const inputId = `annotation-editor-field-${field.field_key}`
  const inputProps: FieldRowInputProps = {
    ariaLabel: field.label,
    disabled: field.read_only,
    field,
    inputId,
    onChange,
    value: resolvedValue,
  }

  return (
    <Box
      data-field-key={field.field_key}
      data-field-path={resolveEnvelopeFieldPath(field)}
      data-testid={`field-row-${field.field_key}`}
      sx={{
        display: 'grid',
        gridTemplateColumns: {
          xs: '1fr',
          md: 'minmax(128px, 0.34fr) minmax(0, 1fr)',
        },
        columnGap: 1.25,
        rowGap: 0.15,
        alignItems: {
          xs: 'stretch',
          md: 'start',
        },
      }}
    >
      <Box
        sx={{
          alignSelf: {
            xs: 'flex-start',
            md: 'flex-start',
          },
          pt: {
            xs: 0,
            md: 0.5,
          },
        }}
      >
        <Typography
          component="label"
          htmlFor={inputId}
          variant="body2"
          sx={{
            color: "text.secondary",
            display: 'block',
            fontWeight: 600,
            lineHeight: 1.25,
            textAlign: 'left'
          }}>
          {field.label}
        </Typography>
        {labelSubtitleSlot}
      </Box>

      <Box
        sx={{
          alignItems: 'start',
          columnGap: 1,
          display: 'grid',
          gridTemplateColumns: '1fr',
          minWidth: 0,
          rowGap: 0.45,
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          {renderInput ? renderInput(inputProps) : renderDefaultInput(inputProps)}
        </Box>
        <Box
          data-testid={`field-validation-slot-${field.field_key}`}
          sx={{
            alignItems: 'center',
            display: validationSlot ? 'flex' : 'none',
            justifyContent: 'flex-start',
            minWidth: 0,
            mt: 0.15,
            '&:empty': { display: 'none' },
          }}
        >
          {validationSlot}
        </Box>
      </Box>

      <Box
        data-testid={`field-evidence-slot-${field.field_key}`}
        sx={{
          gridColumn: { md: '2' },
          display: evidenceSlot ? 'flex' : 'none',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 0.5,
          mt: evidenceSlot ? 0.25 : 0,
          '&:empty': { display: 'none', marginTop: 0 },
        }}
      >
        {evidenceSlot}
      </Box>

      <Box
        data-testid={`field-revert-slot-${field.field_key}`}
        sx={{
          gridColumn: { md: '2' },
          display: revertSlot ? 'flex' : 'none',
          alignItems: 'center',
          justifyContent: {
            xs: 'flex-start',
            md: 'flex-end',
          },
          '&:empty': { display: 'none' },
        }}
      >
        {revertSlot}
      </Box>
    </Box>
  );
}
