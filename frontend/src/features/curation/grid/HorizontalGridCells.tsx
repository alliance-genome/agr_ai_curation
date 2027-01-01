import FindInPageOutlinedIcon from '@mui/icons-material/FindInPageOutlined'
import { Box, ButtonBase, IconButton, Stack, Tooltip, Typography } from '@mui/material'
import { alpha } from '@mui/material/styles'

import {
  buildNavigationCommandFromEnvelopeEvidenceProjection,
  type EvidenceNavigationCommand,
} from '@/features/curation/evidence'
import type {
  CurationCandidateStatus,
  CurationDraftField,
  DomainEnvelopeEvidenceAnchorProjection,
} from '@/features/curation/types'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import {
  ScientificMarkupText,
  stripScientificMarkup,
} from '@/features/curation/scientificMarkup'
import { MONO_FONT_FAMILY } from '@/theme'
import type {
  HorizontalGridContextCell,
  HorizontalGridFieldCell,
} from './horizontalGridModel'
import {
  formatHorizontalGridValue,
  HORIZONTAL_GRID_UNRESOLVED_TEXT,
  horizontalGridLookupResult,
  horizontalGridPaperWording,
  horizontalGridResolvedStatusLabel,
  horizontalGridValidationDetails,
  horizontalGridValidatorWords,
} from './horizontalGridFormatting'
import { normalizeCandidateMatches } from './candidateMatches'

const TOOLTIP_CANDIDATE_CAP = 5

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
        fontSize: '0.6875rem',
        lineHeight: 1.35,
        overflow: 'hidden',
        overflowWrap: 'anywhere',
        WebkitBoxOrient: 'vertical',
        WebkitLineClamp: 2,
      }}
    >
      <Box component="span" sx={{ fontWeight: 600 }}>Rationale: </Box>
      {rationale.value ?? (
        <Box component="span" sx={{ fontStyle: 'italic' }}>Not recorded</Box>
      )}
    </Typography>
  )
}

const RESOLUTION_LINE_SX = {
  display: '-webkit-box',
  fontSize: '0.6875rem',
  lineHeight: 1.3,
  overflow: 'hidden',
  overflowWrap: 'anywhere',
  WebkitBoxOrient: 'vertical',
  WebkitLineClamp: 1,
} as const

// Read by screen readers, not shown; the clamped lines keep their full text in
// the DOM, and the Inspector drawer shows everything in full for keyboard users.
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
        borderRadius: '4px',
        backgroundColor: theme.palette.mode === 'dark'
          ? 'rgba(168, 85, 247, 0.18)'
          : 'rgba(126, 34, 206, 0.1)',
        color: theme.palette.mode === 'dark' ? '#d8b4fe' : '#6b21a8',
        fontSize: '0.6875rem',
        fontWeight: 500,
        lineHeight: 1.35,
        px: '5px',
      })}
    >
      Curator override
    </Box>
  )
}

/**
 * The paper wording and the lookup result under a validated value.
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
          <Box component="span" sx={{ fontWeight: 500 }}>Paper wording: </Box>
          {paperWording}
        </Typography>
      ) : null}
      <Typography
        color="text.secondary"
        data-slot="field-lookup-result"
        title={horizontalGridValidationDetails(values).map((lines) => lines.join('\n')).join('\n\n')}
        sx={RESOLUTION_LINE_SX}
      >
        <Box component="span" sx={{ fontWeight: 500 }}>Lookup result: </Box>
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
          sx={{ fontSize: '0.6875rem', fontWeight: 600, lineHeight: 1.3, overflowWrap: 'anywhere' }}
        >
          {message}
        </Typography>
      ))}
    </Box>
  )
}

export function horizontalGridCellPlainTitle(cell: HorizontalGridFieldCell): string | undefined {
  const pairs = cell.displayPairs ?? []
  if (pairs.length > 0 && cell.displayText !== HORIZONTAL_GRID_UNRESOLVED_TEXT) {
    return pairs
      .map((pair) => {
        const cleanLabel = stripScientificMarkup(pair.primaryLabel)
        return pair.identifierText ? `${cleanLabel} (${pair.identifierText})` : cleanLabel
      })
      .join(', ')
  }
  if (cell.displayText === null) {
    return undefined
  }
  return stripScientificMarkup(cell.displayText)
}

export function HorizontalGridCoupledValue({
  cell,
  showIdentifiers = true,
  clampLines,
}: {
  cell: HorizontalGridFieldCell
  showIdentifiers?: boolean
  clampLines?: number
}) {
  const value = cell.displayText
  const pairs = cell.displayPairs ?? []
  const plainTitle = horizontalGridCellPlainTitle(cell)

  if (pairs.length > 0 && value !== HORIZONTAL_GRID_UNRESOLVED_TEXT) {
    return (
      <Stack data-slot="field-value" spacing={0.375} title={plainTitle} sx={{ minWidth: 0, width: '100%' }}>
        {pairs.map((pair, index) => (
          <Stack key={`${index}:${pair.primaryLabel}:${pair.identifierText ?? ''}`} spacing={0.25} sx={{ minWidth: 0 }}>
            <Typography
              component="span"
              data-slot="field-primary-label"
              sx={{
                color: pair.primaryLabel === HORIZONTAL_GRID_UNRESOLVED_TEXT ? 'error.main' : 'text.primary',
                fontSize: '0.8125rem',
                fontWeight: 500,
                lineHeight: 1.3,
                overflowWrap: 'anywhere',
                ...(clampLines
                  ? {
                      display: '-webkit-box',
                      overflow: 'hidden',
                      WebkitBoxOrient: 'vertical',
                      WebkitLineClamp: clampLines,
                    }
                  : {}),
              }}
            >
              <ScientificMarkupText text={pair.primaryLabel} />
            </Typography>
            {showIdentifiers && pair.identifierText ? (
              <Box
                component="span"
                data-slot="field-identifier-badge"
                sx={(theme) => ({
                  alignSelf: 'flex-start',
                  maxWidth: '100%',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  fontFamily: MONO_FONT_FAMILY,
                  fontSize: '0.6875rem',
                  fontWeight: 500,
                  lineHeight: 1.35,
                  px: '5px',
                  py: '1px',
                  borderRadius: '4px',
                  border: `1px solid ${theme.palette.mode === 'dark' ? alpha(theme.palette.common.white, 0.14) : theme.palette.divider}`,
                  backgroundColor: theme.palette.mode === 'dark'
                    ? alpha(theme.palette.common.white, 0.06)
                    : alpha(theme.palette.primary.main, 0.05),
                  color: 'text.secondary',
                })}
              >
                {pair.identifierText}
              </Box>
            ) : null}
          </Stack>
        ))}
      </Stack>
    )
  }

  return (
    <Typography
      aria-label={value === null ? 'Empty value' : undefined}
      color={value === HORIZONTAL_GRID_UNRESOLVED_TEXT ? 'error.main' : 'text.primary'}
      data-slot="field-value"
      title={plainTitle}
      sx={{
        ...(clampLines
          ? {
              display: '-webkit-box',
              overflow: 'hidden',
              WebkitBoxOrient: 'vertical',
              WebkitLineClamp: clampLines,
            }
          : {}),
        overflowWrap: 'anywhere',
        fontSize: '0.8125rem',
        fontWeight: 500,
        lineHeight: 1.3,
        whiteSpace: 'pre-wrap',
      }}
    >
      {value !== null ? <ScientificMarkupText text={value} /> : '—'}
    </Typography>
  )
}

export function HorizontalGridContextCellContent({
  active,
  cell,
  onEvidence,
  onInspect,
  onSelect,
}: {
  active: boolean
  cell: HorizontalGridContextCell
  onEvidence: (
    projection: DomainEnvelopeEvidenceAnchorProjection,
    command: EvidenceNavigationCommand | null,
    anchorEl: HTMLElement,
  ) => void
  onInspect: (anchorEl: HTMLElement) => void
  onSelect: () => void
}) {
  return (
    <Stack
      spacing={0.5}
      sx={{ minWidth: 0, px: '10px', py: '8px', position: 'relative' }}
    >
      <ButtonBase
        aria-label={`Select and inspect ${stripScientificMarkup(cell.value.identityLabel)}`}
        aria-pressed={active}
        data-testid={`horizontal-grid-context-${cell.value.candidateId}`}
        onClick={(event) => {
          event.stopPropagation()
          onSelect()
          onInspect(event.currentTarget)
        }}
        sx={(theme) => ({
          alignItems: 'stretch',
          borderRadius: '4px',
          display: 'flex',
          justifyContent: 'flex-start',
          minWidth: 0,
          textAlign: 'left',
          width: '100%',
          '&:focus-visible': {
            outline: `2px solid ${theme.palette.primary.main}`,
            outlineOffset: '2px',
          },
        })}
      >
        <Stack
          spacing={0.25}
          sx={{
            minWidth: 0,
            width: '100%',
          }}
        >
          <Typography
            noWrap
            title={stripScientificMarkup(cell.value.identityLabel)}
            sx={{
              fontSize: '0.8125rem',
              fontWeight: 600,
              lineHeight: 1.3,
              color: 'text.primary',
            }}
          >
            <ScientificMarkupText text={cell.value.identityLabel} />
          </Typography>
          {cell.value.secondaryLabel ? (
            <Typography
              noWrap
              title={cell.value.secondaryLabel}
              sx={{
                fontSize: '0.6875rem',
                lineHeight: 1.3,
                color: 'text.secondary',
              }}
            >
              {cell.value.secondaryLabel}
            </Typography>
          ) : null}
          <HorizontalGridRationaleLine rationale={cell.value.rationale} />
        </Stack>
      </ButtonBase>

      {cell.evidence.length > 0 ? (
        <Stack
          direction="row"
          spacing={0.375}
          sx={{ alignItems: 'center', flexWrap: 'wrap' }}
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
                      ? `Show ${evidenceActionLabel} ${evidenceNumber} for ${stripScientificMarkup(cell.value.identityLabel)}`
                      : `${evidenceLabel} ${evidenceNumber} for ${stripScientificMarkup(cell.value.identityLabel)} has no evidence location`}
                    disabled={!canOpenDetails}
                    onClick={canOpenDetails
                      ? (event) => {
                          event.stopPropagation()
                          onSelect()
                          onEvidence(projection, command, event.currentTarget)
                        }
                      : undefined}
                    size="small"
                    sx={(theme) => ({
                      borderRadius: '4px',
                      height: 22,
                      width: 22,
                      p: 0,
                      border: `1px solid ${theme.palette.divider}`,
                      color: theme.palette.text.secondary,
                      '&:hover': {
                        color: theme.palette.primary.main,
                        borderColor: alpha(theme.palette.primary.main, 0.45),
                      },
                    })}
                  >
                    <FindInPageOutlinedIcon sx={{ fontSize: 13 }} />
                  </IconButton>
                </span>
              </Tooltip>
            )
          })}
        </Stack>
      ) : null}
    </Stack>
  )
}

export function HorizontalGridFieldCellContent({
  active,
  candidateStatus,
  cell,
  field,
  onSelect,
  showIdentifiers = true,
  state,
}: {
  active: boolean
  candidateStatus?: CurationCandidateStatus
  cell: HorizontalGridFieldCell
  field: CurationDraftField | null
  onSelect: () => void
  showIdentifiers?: boolean
  state: FieldStateKind | null
}) {
  if (!field || !cell.hasField) {
    return (
      <Typography
        sx={{
          color: 'text.disabled',
          fontSize: '0.75rem',
          fontStyle: 'italic',
        }}
      >
        Not available
      </Typography>
    )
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
    ? horizontalGridResolvedStatusLabel({
        curatorOverride: cell.curatorOverride,
        extractorComparisonOutcome: cell.extractorComparison?.outcome,
        candidateStatus,
      })
    : state === 'needs-review'
      ? 'Needs review'
      : 'Not validated'

  const renderValidationDot = () => {
    if (state === 'resolved') {
      return (
        <Box
          aria-hidden="true"
          component="span"
          data-slot="field-vdot"
          sx={(theme) => ({
            width: 15,
            height: 15,
            mt: '2px',
            borderRadius: '50%',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontSize: '10px',
            fontWeight: 600,
            flexShrink: 0,
            backgroundColor: alpha(theme.palette.success.main, theme.palette.mode === 'dark' ? 0.16 : 0.12),
            color: theme.palette.mode === 'dark' ? theme.palette.success.light : theme.palette.success.dark,
          })}
        >
          ✓
        </Box>
      )
    }

    if (state === 'needs-review' || state === 'ai-unconfirmed') {
      const isWarning = state === 'needs-review'
      const allCandidates = normalizeCandidateMatches(cell.fieldValidation?.candidate_matches)
      const primaryCandidates = allCandidates.filter((item) => item.disposition !== 'excluded')
      const tooltipPool = primaryCandidates.length > 0 ? primaryCandidates : allCandidates
      const tooltipCandidates = tooltipPool.slice(0, TOOLTIP_CANDIDATE_CAP)
      const overflowCandidates = Math.max(0, tooltipPool.length - tooltipCandidates.length)
      return (
        <Tooltip
          arrow
          title={(
            <Stack spacing={0.625} sx={{ maxWidth: 320 }}>
              {stateMessages.length > 0
                ? stateMessages.map((message, index) => (
                    <Typography key={`${index}:${message}`} variant="caption">{message}</Typography>
                  ))
                : <Typography variant="caption">{stateLabel}</Typography>}
              {tooltipCandidates.length > 0 ? (
                <Stack
                  data-slot="field-tooltip-candidates"
                  spacing={0.375}
                  sx={{
                    borderTop: '1px solid rgba(255, 255, 255, 0.22)',
                    pt: 0.5,
                  }}
                >
                  <Typography sx={{ fontSize: '0.6875rem', fontWeight: 700 }} variant="caption">
                    {primaryCandidates.length > 0
                      ? `Candidate matches (${tooltipPool.length})`
                      : `Excluded candidates (${tooltipPool.length})`}
                  </Typography>
                  {tooltipCandidates.map((candidate) => (
                    <Box key={candidate.key} sx={{ fontSize: '0.6875rem', lineHeight: 1.3 }}>
                      <Box component="span" sx={{ fontWeight: 600 }}>
                        {candidate.label
                          ? <ScientificMarkupText text={candidate.label} />
                          : candidate.identifier}
                      </Box>
                      {candidate.identifier && candidate.identifier !== candidate.label ? (
                        <Box component="span" sx={{ fontFamily: MONO_FONT_FAMILY, ml: 0.5, opacity: 0.9 }}>
                          {candidate.identifier}
                        </Box>
                      ) : null}
                      {candidate.dispositionLabel ? (
                        <Box component="span" sx={{ ml: 0.5, opacity: 0.8 }}>
                          {`· ${candidate.dispositionLabel}`}
                        </Box>
                      ) : null}
                      {candidate.reason ? (
                        <Typography
                          data-slot="field-tooltip-candidate-reason"
                          sx={{
                            display: '-webkit-box',
                            fontSize: '0.65625rem',
                            lineHeight: 1.25,
                            opacity: 0.88,
                            overflow: 'hidden',
                            overflowWrap: 'anywhere',
                            WebkitBoxOrient: 'vertical',
                            WebkitLineClamp: 2,
                          }}
                          variant="caption"
                        >
                          {candidate.reason}
                        </Typography>
                      ) : null}
                    </Box>
                  ))}
                  {overflowCandidates > 0 ? (
                    <Typography sx={{ fontSize: '0.65625rem', opacity: 0.85 }} variant="caption">
                      {`+${overflowCandidates} more`}
                    </Typography>
                  ) : null}
                </Stack>
              ) : null}
            </Stack>
          )}
        >
          <Box
            aria-label={`${stateLabel}${stateMessages.length > 0 ? `: ${stateMessages.join(' ')}` : ''}`}
            component="span"
            data-severity={isWarning ? 'warning' : 'error'}
            data-slot="field-state-marker"
            role="img"
            tabIndex={0}
            sx={(theme) => ({
              width: 15,
              height: 15,
              mt: '2px',
              borderRadius: '50%',
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: '10px',
              fontWeight: 600,
              flexShrink: 0,
              backgroundColor: isWarning
                ? alpha(theme.palette.warning.main, theme.palette.mode === 'dark' ? 0.2 : 0.14)
                : alpha(theme.palette.error.main, theme.palette.mode === 'dark' ? 0.2 : 0.12),
              color: isWarning
                ? (theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark)
                : (theme.palette.mode === 'dark' ? theme.palette.error.light : theme.palette.error.dark),
            })}
          >
            <Box aria-hidden="true" component="span" data-slot="field-state-marker-icon">
              {isWarning ? '!' : '×'}
            </Box>
            <Box component="span" data-slot="field-state-marker-text" sx={VISUALLY_HIDDEN_SX}>
              {stateMessages.join(' ') || stateLabel}
            </Box>
          </Box>
        </Tooltip>
      )
    }

    return (
      <Box
        aria-hidden="true"
        component="span"
        data-slot="field-vdot"
        sx={{
          width: 15,
          height: 15,
          mt: '2px',
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          fontSize: '11px',
          color: 'text.disabled',
          flexShrink: 0,
        }}
      >
        ·
      </Box>
    )
  }

  return (
    <Stack
      direction="row"
      spacing={0.875}
      sx={{
        alignItems: 'flex-start',
        minWidth: 0,
        width: '100%',
      }}
    >
      {renderValidationDot()}
      <Stack
        spacing={0.25}
        sx={{
          minWidth: 0,
          flex: 1,
        }}
      >
        <ButtonBase
          aria-describedby={cell.resolutionDescribedBy.length > 0
            ? cell.resolutionDescribedBy.join(' ')
            : undefined}
          aria-label={`Select ${field.label} for ${cell.fieldPath}: ${horizontalGridCellPlainTitle(cell) ?? 'Empty value'}`
            + `${cell.curatorOverride ? ', curator override' : ''}. ${stateLabel}.`}
          aria-pressed={active}
          data-field-key={field.field_key}
          data-testid={`horizontal-grid-field-${field.field_key}`}
          onClick={(event) => {
            event.stopPropagation()
            onSelect()
          }}
          sx={{
            alignItems: 'flex-start',
            borderRadius: '4px',
            display: 'flex',
            justifyContent: 'flex-start',
            minWidth: 0,
            textAlign: 'left',
            width: '100%',
          }}
        >
          <HorizontalGridCoupledValue
            cell={cell}
            clampLines={2}
            showIdentifiers={showIdentifiers}
          />
        </ButtonBase>
        <HorizontalGridOverrideBadge cell={cell} />
        <HorizontalGridResolutionLines cell={cell} />
      </Stack>
    </Stack>
  )
}
