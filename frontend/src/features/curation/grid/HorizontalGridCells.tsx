import FindInPageOutlinedIcon from '@mui/icons-material/FindInPageOutlined'
import { Box, ButtonBase, IconButton, Stack, Tooltip, Typography } from '@mui/material'

import {
  buildNavigationCommandFromEnvelopeEvidenceProjection,
  type EvidenceNavigationCommand,
} from '@/features/curation/evidence'
import type {
  CurationDraftField,
  DomainEnvelopeEvidenceAnchorProjection,
} from '@/features/curation/types'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import type {
  HorizontalGridContextCell,
  HorizontalGridFieldCell,
} from './horizontalGridModel'
import {
  formatHorizontalGridValue,
  HORIZONTAL_GRID_UNRESOLVED_TEXT,
  horizontalGridLookupResult,
  horizontalGridPaperWording,
  horizontalGridValidationDetails,
  horizontalGridValidatorWords,
} from './horizontalGridFormatting'

export function contextEvidenceFieldPath(
  projection: DomainEnvelopeEvidenceAnchorProjection,
): string | null {
  const fieldPath = projection.field_path?.trim()
  return fieldPath ? fieldPath : null
}

export function contextEvidenceLabel(
  projection: DomainEnvelopeEvidenceAnchorProjection,
): string {
  const fieldPath = contextEvidenceFieldPath(projection)
  return fieldPath ? `Field evidence (${fieldPath})` : 'Object evidence'
}

export function HorizontalGridRationaleLine({
  rationale,
}: {
  rationale: HorizontalGridContextCell['value']['rationale']
}) {
  if (!rationale) {
    return null
  }

  return (
    <Typography
      color={rationale.value === null ? 'text.disabled' : 'text.secondary'}
      data-slot="row-rationale"
      title={rationale.value ?? undefined}
      sx={{
        display: '-webkit-box',
        fontSize: 11,
        lineHeight: 1.25,
        overflow: 'hidden',
        overflowWrap: 'anywhere',
        WebkitBoxOrient: 'vertical',
        WebkitLineClamp: 2,
      }}
    >
      <Box component="span" sx={{ fontWeight: 700 }}>Rationale: </Box>
      {rationale.value ?? (
        <Box component="span" sx={{ fontStyle: 'italic' }}>Not recorded</Box>
      )}
    </Typography>
  )
}

const RESOLUTION_LINE_SX = {
  display: '-webkit-box',
  fontSize: 11,
  lineHeight: 1.25,
  overflow: 'hidden',
  overflowWrap: 'anywhere',
  WebkitBoxOrient: 'vertical',
  WebkitLineClamp: 1,
} as const

// Read by screen readers, not shown; the clamped lines keep their full text in
// the DOM, and the Details popover shows everything in full for keyboard users.
const VISUALLY_HIDDEN_SX = {
  border: 0,
  clip: 'rect(0 0 0 0)',
  height: '1px',
  margin: '-1px',
  overflow: 'hidden',
  padding: 0,
  position: 'absolute',
  whiteSpace: 'nowrap',
  width: '1px',
} as const

/** A visible mark on every cell whose value a curator resolved (a validation override). */
export function HorizontalGridOverrideBadge({ cell }: { cell: HorizontalGridFieldCell }) {
  if (!cell.curatorOverride) {
    return null
  }

  return (
    <Box
      component="span"
      data-slot="field-override-badge"
      sx={(theme) => ({
        alignSelf: 'flex-start',
        border: `1px solid ${theme.palette.info.main}`,
        borderRadius: '4px',
        color: theme.palette.mode === 'light' ? theme.palette.info.dark : theme.palette.info.light,
        fontSize: 10,
        fontWeight: 700,
        lineHeight: 1.3,
        px: '4px',
      })}
    >
      Curator override
    </Box>
  )
}

/**
 * The paper wording and the lookup result under a validated value (ALL-1283).
 * Each value's lines appear once per row, on the first cell that shows it.
 * Who made a curator override, the validator's explanation and message
 * follow the lookup result for screen readers and in the line's title. An
 * open validator disagreement with a curator override is shown in full.
 */
export function HorizontalGridResolutionLines({ cell }: { cell: HorizontalGridFieldCell }) {
  const values = cell.resolutionDetails
  if (values.length === 0) {
    return null
  }

  const paperWording = horizontalGridPaperWording(values)
  const disagreements = values.flatMap((value) => value.override_disagreements)
  // Disagreements are shown in full below, so they are not repeated here.
  const validatorWords = horizontalGridValidatorWords(
    values.map((value) => ({ ...value, override_disagreements: [] })),
  )

  return (
    <Box data-slot="field-resolution" id={cell.resolutionLinesId ?? undefined} sx={{ minWidth: 0 }}>
      {paperWording ? (
        <Typography
          color="text.secondary"
          data-slot="field-paper-wording"
          title={paperWording}
          sx={RESOLUTION_LINE_SX}
        >
          <Box component="span" sx={{ fontWeight: 700 }}>Paper wording: </Box>
          {paperWording}
        </Typography>
      ) : null}
      <Typography
        color="text.secondary"
        data-slot="field-lookup-result"
        title={horizontalGridValidationDetails(values).map((lines) => lines.join('\n')).join('\n\n')}
        sx={RESOLUTION_LINE_SX}
      >
        <Box component="span" sx={{ fontWeight: 700 }}>Lookup result: </Box>
        {horizontalGridLookupResult(values)}
        {validatorWords.length > 0 ? (
          <Box component="span" data-slot="field-validator-words" sx={VISUALLY_HIDDEN_SX}>
            {`. ${validatorWords.join('. ')}`}
          </Box>
        ) : null}
      </Typography>
      {disagreements.map((message, index) => (
        <Typography
          color="warning.dark"
          data-slot="field-override-disagreement"
          key={index}
          sx={{ fontSize: 11, fontWeight: 700, lineHeight: 1.25, overflowWrap: 'anywhere' }}
        >
          {message}
        </Typography>
      ))}
    </Box>
  )
}

export function HorizontalGridContextCellContent({
  active,
  cell,
  onEvidence,
  onSelect,
}: {
  active: boolean
  cell: HorizontalGridContextCell
  onEvidence: (
    projection: DomainEnvelopeEvidenceAnchorProjection,
    command: EvidenceNavigationCommand | null,
    anchorEl: HTMLElement,
  ) => void
  onSelect: () => void
}) {
  return (
    <Stack
      spacing={0.25}
      sx={{ height: '100%', minWidth: 0, p: '6px 8px 30px 9px', position: 'relative' }}
    >
      <ButtonBase
        aria-label={`Select ${cell.value.identityLabel}`}
        aria-pressed={active}
        data-testid={`horizontal-grid-context-${cell.value.candidateId}`}
        onClick={onSelect}
        sx={{
          alignItems: 'stretch',
          borderRadius: 1,
          display: 'flex',
          justifyContent: 'flex-start',
          minWidth: 0,
          textAlign: 'left',
          width: '100%',
        }}
      >
        <Stack
          spacing={0.25}
          sx={{
            minWidth: 0,
            width: "100%"
          }}>
          <Typography noWrap variant="body2" sx={{
            fontWeight: 750
          }}>
            {cell.value.identityLabel}
          </Typography>
          {cell.value.secondaryLabel ? (
            <Typography noWrap variant="caption" sx={{
              color: "text.secondary"
            }}>
              {cell.value.secondaryLabel}
            </Typography>
          ) : null}
          <HorizontalGridRationaleLine rationale={cell.value.rationale} />
        </Stack>
      </ButtonBase>
      {cell.evidence.length > 0 ? (
        <Stack
          direction="row"
          spacing={0.25}
          sx={(theme) => ({
            bottom: 4,
            left: 7,
            position: 'absolute',
            p: '2px',
            border: `1px solid ${theme.palette.divider}`,
            borderRadius: '6px',
            backgroundColor: theme.palette.mode === 'light' ? 'rgba(247, 249, 248, 0.94)' : theme.palette.grey[800],
            '& .MuiIconButton-root': {
              color: theme.palette.mode === 'light' ? '#60757a' : theme.palette.text.secondary,
              transition: 'background 140ms ease, box-shadow 140ms ease, color 140ms ease',
            },
            '& .MuiIconButton-root:hover, & .MuiIconButton-root:focus-visible': {
              backgroundColor: theme.palette.background.paper,
              boxShadow: '0 1px 3px rgba(30, 51, 59, 0.13)',
              color: theme.palette.mode === 'light' ? '#176c66' : theme.palette.primary.light,
            },
          })}
        >
          {cell.evidence.map((projection, index) => {
            const command = buildNavigationCommandFromEnvelopeEvidenceProjection(projection)
            const evidenceNumber = index + 1
            const evidenceLabel = contextEvidenceLabel(projection)
            const fieldPath = contextEvidenceFieldPath(projection)
            const evidenceActionLabel = fieldPath
              ? `field evidence (${fieldPath})`
              : 'object evidence'
            const canOpenDetails = Boolean(command || fieldPath)

            return (
              <Tooltip
                key={projection.anchor_id}
                title={command
                  ? `Show ${evidenceActionLabel} ${evidenceNumber}`
                  : fieldPath
                    ? `Show ${evidenceActionLabel} ${evidenceNumber} (PDF location unavailable)`
                    : 'Evidence location unavailable'}
              >
                <span>
                  <IconButton
                    aria-label={canOpenDetails
                      ? `Show ${evidenceActionLabel} ${evidenceNumber} for ${cell.value.identityLabel}`
                      : `${evidenceLabel} ${evidenceNumber} for ${cell.value.identityLabel} has no evidence location`}
                    disabled={!canOpenDetails}
                    onClick={canOpenDetails
                      ? (event) => {
                          onSelect()
                          onEvidence(projection, command, event.currentTarget)
                        }
                      : undefined}
                    size="small"
                    sx={{ borderRadius: '4px', height: 23, width: 23 }}
                  >
                    <FindInPageOutlinedIcon sx={{ fontSize: 14 }} />
                  </IconButton>
                </span>
              </Tooltip>
            )
          })}
        </Stack>
      ) : null}
    </Stack>
  );
}

export function HorizontalGridFieldCellContent({
  active,
  cell,
  field,
  onSelect,
  state,
}: {
  active: boolean
  cell: HorizontalGridFieldCell
  field: CurationDraftField | null
  onSelect: () => void
  state: FieldStateKind | null
}) {
  if (!field || !cell.hasField) {
    return (
      <Typography
        variant="body2"
        sx={{
          color: "text.disabled",
          fontStyle: "italic"
        }}>Not available
              </Typography>
    );
  }

  const value = cell.displayText
  const validationMessages = cell.validation.summaries.flatMap((summary) => summary.messages)
  const extractorValue = cell.extractorComparison
    ? formatHorizontalGridValue(cell.extractorComparison.value)
    : null
  const comparisonMessage = cell.extractorComparison?.outcome === 'different'
    ? `Extractor proposed ${extractorValue}; validator resolved ${value}. Curator review is needed.`
    : cell.extractorComparison?.outcome === 'unresolved'
      ? `Extractor proposed ${extractorValue}, but the validator did not resolve a canonical value.`
      : null
  // An open disagreement with a curator override is what needs review.
  const stateMessages = cell.overrideDisagreements.length > 0
    ? cell.overrideDisagreements
    : comparisonMessage ? [comparisonMessage] : validationMessages
  const stateLabel = state === 'resolved'
    ? 'Curator validated'
    : state === 'needs-review'
      ? 'Needs review'
      : 'Not validated'

  return (
    <Stack
      spacing={0.35}
      sx={{
        minWidth: 0,
        width: "100%"
      }}>
      <ButtonBase
        aria-describedby={cell.resolutionDescribedBy.length > 0
          ? cell.resolutionDescribedBy.join(' ')
          : undefined}
        aria-label={`Select ${field.label} for ${cell.fieldPath}: ${value ?? 'Empty value'}`
          + `${cell.curatorOverride ? ', curator override' : ''}. ${stateLabel}.`}
        aria-pressed={active}
        data-field-key={field.field_key}
        data-testid={`horizontal-grid-field-${field.field_key}`}
        onClick={onSelect}
        sx={{
          alignItems: 'flex-start',
          borderRadius: 1,
          display: 'flex',
          justifyContent: 'flex-start',
          minWidth: 0,
          textAlign: 'left',
          width: '100%',
        }}
      >
        <Stack
          direction="row"
          sx={{
            minWidth: 0,
            width: "100%"
          }}>
          <Typography
            aria-label={value === null ? 'Empty value' : undefined}
            color={value === HORIZONTAL_GRID_UNRESOLVED_TEXT ? 'error.main' : undefined}
            data-slot="field-value"
            title={value ?? undefined}
            sx={{
              display: '-webkit-box',
              overflow: 'hidden',
              overflowWrap: 'anywhere',
              WebkitBoxOrient: 'vertical',
              WebkitLineClamp: 1,
              fontSize: 12,
              fontWeight: 670,
              lineHeight: 1.22,
              whiteSpace: 'pre-wrap',
            }}
          >
            {value ?? '—'}
          </Typography>
        </Stack>
      </ButtonBase>
      <HorizontalGridOverrideBadge cell={cell} />
      <HorizontalGridResolutionLines cell={cell} />
      {state === 'needs-review' || state === 'ai-unconfirmed' ? (
        <Tooltip
          arrow
          title={(
            <Stack spacing={0.5}>
              {stateMessages.length > 0
                ? stateMessages.map((message, index) => (
                    <Typography key={`${index}:${message}`} variant="caption">{message}</Typography>
                  ))
                : <Typography variant="caption">{stateLabel}</Typography>}
            </Stack>
          )}
        >
          <Box
            aria-label={`${stateLabel}${stateMessages.length > 0 ? `: ${stateMessages.join(' ')}` : ''}`}
            component="span"
            data-severity={state === 'needs-review' ? 'warning' : 'error'}
            data-slot="field-state-marker"
            role="img"
            sx={{ alignSelf: 'flex-start', display: 'inline-flex' }}
            tabIndex={0}
          >
            <Box aria-hidden="true" component="span" data-slot="field-state-marker-icon">
              {state === 'needs-review' ? '!' : '×'}
            </Box>
            <Box component="span" data-slot="field-state-marker-text">
              {stateMessages.join(' ') || stateLabel}
            </Box>
          </Box>
        </Tooltip>
      ) : null}
    </Stack>
  );
}
