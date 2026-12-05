import EditOutlinedIcon from '@mui/icons-material/EditOutlined'
import FindInPageOutlinedIcon from '@mui/icons-material/FindInPageOutlined'
import UndoOutlinedIcon from '@mui/icons-material/UndoOutlined'
import {
  IconButton,
  Stack,
  Tooltip,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import type { CurationDraftField, DomainEnvelopeReviewResolvedValue } from '@/features/curation/types'
import type { HorizontalGridFieldCell } from './horizontalGridModel'

export interface HorizontalGridCellActionsProps {
  cell: HorizontalGridFieldCell
  field: CurationDraftField | null
  isSaving: boolean
  onEdit: (field: CurationDraftField) => void
  onDetails: (anchorEl: HTMLElement) => void
  onRemoveOverride: (value: DomainEnvelopeReviewResolvedValue) => void
  onSelect: () => void
  recordLabel: string
}

export default function HorizontalGridCellActions({
  cell,
  field,
  isSaving,
  onEdit,
  onDetails,
  onRemoveOverride,
  onSelect,
  recordLabel,
}: HorizontalGridCellActionsProps) {
  if (!field || !cell.hasField) {
    return null
  }

  // A value's own leaves are read-only in the grid even where the draft field is not.
  const readOnly = cell.readOnly ?? true
  const mutationDisabled = readOnly || isSaving
  // A cell overriding one value can remove its override here; a list cell
  // removes an element's override from the editor, which picks the element.
  const [onlyTarget] = cell.overrideTargets
  const removableOverride = cell.overrideTargets.length === 1 && onlyTarget?.curator_override
    ? onlyTarget
    : null
  const fieldValue = cell.displayText ?? 'Not available'
  const actionContext = `${field.label}: ${fieldValue} in ${recordLabel}`

  return (
    <Stack
      aria-label={`Actions for ${actionContext}`}
      direction="row"
      role="group"
      spacing={0.25}
      sx={(theme) => ({
        alignSelf: 'flex-start',
        p: '2px',
        border: `1px solid ${theme.palette.divider}`,
        borderRadius: '6px',
        backgroundColor: theme.palette.background.paper,
        boxShadow: theme.palette.mode === 'dark'
          ? '0 2px 8px rgba(0, 0, 0, 0.4)'
          : '0 2px 8px rgba(15, 23, 42, 0.12)',
        '& .MuiIconButton-root': {
          color: theme.palette.text.secondary,
          transition: 'background 140ms ease, color 140ms ease',
        },
        '& .MuiIconButton-root.Mui-disabled': {
          color: theme.palette.text.disabled,
          opacity: 0.45,
        },
        '& .MuiIconButton-root:hover, & .MuiIconButton-root:focus-visible': {
          backgroundColor: alpha(theme.palette.primary.main, 0.1),
          color: theme.palette.primary.main,
        },
      })}
    >
      <Tooltip title="Inspect evidence & validation">
        <IconButton
          aria-label={`Show evidence and validation details for ${actionContext}`}
          onClick={(event) => {
            event.stopPropagation()
            onSelect()
            onDetails(event.currentTarget)
          }}
          size="small"
          sx={{ borderRadius: '4px', height: 22, width: 22 }}
        >
          <FindInPageOutlinedIcon sx={{ fontSize: 13 }} />
        </IconButton>
      </Tooltip>
      <Tooltip title={readOnly ? 'Read-only field' : 'Edit field'}>
        <span>
          <IconButton
            aria-label={readOnly
              ? `Edit unavailable for ${actionContext}. Read-only field.`
              : `Edit ${actionContext}`}
            disabled={mutationDisabled}
            onClick={(event) => {
              event.stopPropagation()
              onSelect()
              onEdit(field)
            }}
            size="small"
            sx={{ borderRadius: '4px', height: 22, width: 22 }}
          >
            <EditOutlinedIcon sx={{ fontSize: 13 }} />
          </IconButton>
        </span>
      </Tooltip>
      {removableOverride ? (
        <Tooltip title="Remove curator override: clears the value, which returns to unresolved">
          <span>
            <IconButton
              aria-label={`Remove curator override for ${actionContext}. The value returns to unresolved.`}
              data-testid={`horizontal-grid-remove-override-${field.field_key}`}
              disabled={isSaving}
              onClick={(event) => {
                event.stopPropagation()
                onSelect()
                onRemoveOverride(removableOverride)
              }}
              size="small"
              sx={{ borderRadius: '4px', height: 22, width: 22 }}
            >
              <UndoOutlinedIcon sx={{ fontSize: 13 }} />
            </IconButton>
          </span>
        </Tooltip>
      ) : null}
    </Stack>
  )
}
