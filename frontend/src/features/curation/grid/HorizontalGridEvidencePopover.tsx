import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'

import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined'
import PriorityHighRoundedIcon from '@mui/icons-material/PriorityHighRounded'
import {
  Box,
  Button,
  ClickAwayListener,
  IconButton,
  Paper,
  Popper,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import { fileDisplayLabel, type ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { buildNavigationCommandFromEnvelopeEvidenceProjection } from '@/features/curation/evidence'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import type {
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeReviewResolvedValue,
} from '@/features/curation/types'
import {
  formatHorizontalGridValue,
  horizontalGridValidationDetails,
} from './horizontalGridFormatting'
import type { HorizontalGridExtractorComparison } from './horizontalGridModel'
import ValidationHistoryPanel from './ValidationHistoryPanel'

export interface HorizontalGridEvidencePopoverTarget {
  sessionId?: string
  candidateId?: string
  anchorEl: HTMLElement
  canonicalFieldValue: string | null
  extractorComparison: HorizontalGridExtractorComparison | null
  fieldLabel: string
  fieldValue: string
  onEvidence: (projection: DomainEnvelopeEvidenceAnchorProjection) => void
  projections: readonly DomainEnvelopeEvidenceAnchorProjection[]
  // Each validated value behind the field, in full (ALL-1283).
  resolutionValues: readonly DomainEnvelopeReviewResolvedValue[]
  sourceMention: string | null
  state: FieldStateKind | null
  validatorResolved: boolean
  validationMessages: readonly string[]
}

function comparisonPresentation(
  outcome: HorizontalGridExtractorComparison['outcome'],
): { heading: string; outcome: string; tone: 'confirmed' | 'warning' | 'error' | 'override' } {
  if (outcome === 'different') {
    return {
      heading: 'Extractor and validator differ — curator review needed',
      outcome: 'The validator resolved a different canonical value from the extractor result.',
      tone: 'warning',
    }
  }
  if (outcome === 'unresolved') {
    return {
      heading: 'Canonical value not resolved',
      outcome: 'The extractor found a value, but the validator did not resolve a canonical value.',
      tone: 'error',
    }
  }
  if (outcome === 'overridden') {
    return {
      heading: 'Curator override',
      outcome: 'The canonical value was accepted by curator override; it was not resolved by the validator.',
      tone: 'override',
    }
  }
  return {
    heading: 'Extractor result confirmed',
    outcome: 'The validator confirmed the extractor result.',
    tone: 'confirmed',
  }
}

export interface HorizontalGridEvidencePopoverProps {
  documentFiles: readonly ViewerFile[]
  onClose: () => void
  onReviewChanged?: () => void | Promise<void>
  beforeReviewChange?: () => Promise<void>
  target: HorizontalGridEvidencePopoverTarget | null
}

const POPPER_MODIFIERS = [
  { name: 'offset', options: { offset: [0, 9] } },
  { name: 'flip', options: { fallbackPlacements: ['top', 'bottom-start', 'top-start'] } },
  { name: 'preventOverflow', options: { altAxis: true, padding: 12, tether: false } },
]

const MAIN_PAPER_LOCATION_LABEL = 'Main paper'
// Distinct from pre-0.12.0 records (absent file_id) and matched files with an empty name (UNNAMED_FILE_LABEL).
const UNAVAILABLE_FILE_LOCATION_LABEL = 'File unavailable'

function evidenceQuote(projection: DomainEnvelopeEvidenceAnchorProjection): string {
  return projection.quote
    ?? projection.anchor.snippet_text
    ?? projection.anchor.sentence_text
    ?? projection.anchor.normalized_text
    ?? 'No quoted passage is available for this evidence anchor.'
}

function evidenceDetailLocation(projection: DomainEnvelopeEvidenceAnchorProjection): string | null {
  const location = [
    projection.page_label
      ? `Page ${projection.page_label}`
      : projection.page_number
        ? `Page ${projection.page_number}`
        : null,
    projection.section_title,
    projection.subsection_title,
    projection.figure_reference,
    projection.table_reference,
  ].filter((item): item is string => Boolean(item))

  return location.length > 0 ? location.join(' · ') : null
}

interface ResolvedEvidenceLocation {
  detailText: string | null
  fileKind: 'main' | 'supplement' | 'unavailable' | null
  fileLabel: string | null
}

function resolveEvidenceLocation(
  projection: DomainEnvelopeEvidenceAnchorProjection,
  filesById: ReadonlyMap<string, ViewerFile>,
): ResolvedEvidenceLocation {
  const detailText = evidenceDetailLocation(projection)
  const fileId = projection.file_id?.trim() || null

  if (!fileId) {
    return {
      detailText,
      fileKind: null,
      fileLabel: null,
    }
  }

  const matchedFile = filesById.get(fileId) ?? null
  if (!matchedFile) {
    return {
      detailText,
      fileKind: 'unavailable',
      fileLabel: UNAVAILABLE_FILE_LOCATION_LABEL,
    }
  }

  if (matchedFile.role === 'main') {
    return {
      detailText,
      fileKind: 'main',
      fileLabel: MAIN_PAPER_LOCATION_LABEL,
    }
  }

  return {
    detailText,
    fileKind: 'supplement',
    fileLabel: fileDisplayLabel({ display_name: matchedFile.display_name.trim() }),
  }
}

function EvidenceLocationFooter({
  filesById,
  projection,
}: {
  filesById: ReadonlyMap<string, ViewerFile>
  projection: DomainEnvelopeEvidenceAnchorProjection
}) {
  const location = resolveEvidenceLocation(projection, filesById)

  if (location.fileKind === 'supplement' && location.fileLabel) {
    return (
      <Typography
        component="footer"
        data-testid="evidence-location"
        sx={{
          alignItems: 'baseline',
          color: 'text.secondary',
          display: 'flex',
          fontFamily: 'inherit',
          fontSize: 9,
          minWidth: 0,
          mt: '5px',
        }}
      >
        <Tooltip title={location.fileLabel}>
          <Box
            component="span"
            data-testid="evidence-location-file"
            tabIndex={0}
            sx={(theme) => ({
              borderRadius: '2px',
              flex: '0 1 auto',
              minWidth: 0,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              '&:focus-visible': {
                outline: `2px solid ${theme.palette.primary.main}`,
                outlineOffset: '1px',
              },
            })}
          >
            {location.fileLabel}
          </Box>
        </Tooltip>
        {location.detailText ? (
          <>
            <Box component="span" sx={{ flexShrink: 0, whiteSpace: 'pre' }}>
              {' · '}
            </Box>
            <Box
              component="span"
              data-testid="evidence-location-detail"
              sx={{
                flexShrink: 0,
                maxWidth: '70%',
                overflowWrap: 'anywhere',
              }}
            >
              {location.detailText}
            </Box>
          </>
        ) : null}
      </Typography>
    )
  }

  const text = location.fileLabel
    ? (location.detailText ? `${location.fileLabel} · ${location.detailText}` : location.fileLabel)
    : (location.detailText ?? 'Document location available through evidence focus')

  return (
    <Typography
      component="footer"
      data-testid="evidence-location"
      sx={{
        color: 'text.secondary',
        fontFamily: 'inherit',
        fontSize: 9,
        mt: '5px',
      }}
    >
      {text}
    </Typography>
  )
}

function statePresentation(state: FieldStateKind | null) {
  if (state === 'resolved') {
    return { color: 'success.main', icon: <CheckRoundedIcon />, label: 'Curator validated' }
  }
  if (state === 'needs-review') {
    return { color: 'warning.main', icon: <PriorityHighRoundedIcon />, label: 'Needs review' }
  }
  if (state === 'ai-unconfirmed') {
    return { color: 'error.main', icon: <ErrorOutlineRoundedIcon />, label: 'Not validated' }
  }
  return { color: 'text.secondary', icon: <InfoOutlinedIcon />, label: 'Context evidence' }
}

export default function HorizontalGridEvidencePopover({
  documentFiles,
  onReviewChanged, beforeReviewChange,
  onClose,
  target,
}: HorizontalGridEvidencePopoverProps) {
  const titleId = useId()
  const filesById = useMemo(
    () => new Map(documentFiles.map((file) => [file.file_id, file])),
    [documentFiles],
  )
  const [showHistory, setShowHistory] = useState(false)
  useEffect(() => setShowHistory(false), [target])
  const [arrowElement, setArrowElement] = useState<HTMLSpanElement | null>(null)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const popperModifiers = useMemo(() => [
    ...POPPER_MODIFIERS,
    { name: 'arrow', options: { element: arrowElement, padding: 18 } },
  ], [arrowElement])
  const handleClose = useCallback(() => {
    const trigger = target?.anchorEl ?? null
    onClose()
    trigger?.focus()
  }, [onClose, target])

  useEffect(() => {
    if (!target) {
      return undefined
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        handleClose()
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [handleClose, target])

  useEffect(() => {
    if (!target) {
      return undefined
    }

    const frame = window.requestAnimationFrame(() => closeButtonRef.current?.focus())
    return () => window.cancelAnimationFrame(frame)
  }, [target])

  const presentation = statePresentation(target?.state ?? null)

  return (
    <Popper
      anchorEl={target?.anchorEl ?? null}
      modifiers={popperModifiers}
      open={target !== null}
      placement="bottom"
      popperOptions={{ strategy: 'fixed' }}
      sx={(theme) => ({ zIndex: theme.zIndex.modal })}
    >
      {({ placement }) => target ? (
        <ClickAwayListener mouseEvent="onMouseDown" onClickAway={handleClose}>
          <Paper
            aria-labelledby={titleId}
            aria-modal="false"
            data-testid="horizontal-grid-evidence-popover"
            role="dialog"
            sx={(theme) => {
              const opensBelow = placement.startsWith('bottom')
              const borderColor = theme.palette.mode === 'light'
                ? theme.palette.grey[400]
                : alpha(theme.palette.common.white, 0.28)

              return {
                position: 'relative',
                width: 'min(390px, calc(100vw - 24px))',
                maxHeight: 'calc(100dvh - 24px)',
                display: 'flex',
                flexDirection: 'column',
                overflow: 'hidden',
                border: `1px solid ${borderColor}`,
                borderRadius: '7px',
                backgroundColor: 'background.paper',
                boxShadow: theme.palette.mode === 'light'
                  ? '0 12px 34px rgba(24, 42, 50, 0.22)'
                  : '0 12px 34px rgba(0, 0, 0, 0.48)',
                '& .evidence-popover-arrow': {
                  position: 'absolute',
                  width: 12,
                  height: 12,
                  ...(opensBelow
                    ? { top: -6 }
                    : { bottom: -6 }),
                  '&::before': {
                    position: 'absolute',
                    inset: 0,
                    borderColor,
                    backgroundColor: 'background.paper',
                    content: '""',
                    transform: 'rotate(45deg)',
                    ...(opensBelow
                      ? { borderLeft: '1px solid', borderTop: '1px solid' }
                      : { borderBottom: '1px solid', borderRight: '1px solid' }),
                  },
                },
              }
            }}
          >
            <Box aria-hidden="true" className="evidence-popover-arrow" ref={setArrowElement} />
            <IconButton
              aria-label="Close evidence details"
              onClick={handleClose}
              ref={closeButtonRef}
              size="small"
              sx={{
                backgroundColor: 'background.paper',
                position: 'absolute',
                right: 8,
                top: 8,
                width: 28,
                height: 28,
                zIndex: 1,
              }}
            >
              <CloseRoundedIcon sx={{ fontSize: 19 }} />
            </IconButton>

            <Box
              data-testid="horizontal-grid-evidence-scroll-region"
              sx={{
                minHeight: 0,
                overflowY: 'auto',
                overscrollBehavior: 'contain',
                p: '17px',
                scrollbarGutter: 'stable',
              }}
            >
              <Stack
                direction="row"
                spacing="10px"
                sx={{
                  alignItems: "flex-start",
                  pr: '20px'
                }}>
              <Box
                aria-hidden="true"
                sx={{
                  alignItems: 'center',
                  color: (theme) => target.state === 'needs-review'
                    ? (theme.palette.mode === 'dark' ? theme.palette.warning.light : '#8a5b0d')
                    : presentation.color,
                  display: 'flex',
                  height: 18,
                  justifyContent: 'center',
                  mt: '2px',
                  width: 18,
                  '& svg': { fontSize: 18 },
                }}
              >
                {presentation.icon}
              </Box>
              <Box sx={{
                minWidth: 0
              }}>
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
                  Evidence &amp; validation details
                </Typography>
                <Typography id={titleId} sx={{ fontSize: 15, fontWeight: 700, lineHeight: 1.25 }}>
                  {target.fieldLabel}: {target.fieldValue}
                </Typography>
              </Box>
              </Stack>

              <Typography
                sx={{
                  color: "text.secondary",
                  display: "block",
                  fontSize: 9,
                  fontWeight: 760,
                  letterSpacing: '0.06em',
                  mt: '14px',
                  textTransform: 'uppercase'
                }}>
              {target.projections.length > 0
                ? 'Highlighted passage from the paper'
                : 'Field-specific evidence'}
              </Typography>
              {target.projections.length > 0 ? (
              <Stack spacing="7px" sx={{ m: '6px 0 12px' }}>
                {target.projections.map((projection, index) => (
                  <Box
                    component="blockquote"
                    key={projection.anchor_id}
                    sx={(theme) => ({
                      m: 0,
                      minWidth: 0,
                      p: '11px 12px',
                      borderLeft: `3px solid ${theme.palette.warning.main}`,
                      backgroundColor: theme.palette.mode === 'light'
                        ? '#fff7d9'
                        : alpha(theme.palette.warning.main, 0.13),
                      color: 'text.primary',
                      fontFamily: 'Georgia, "Times New Roman", serif',
                      fontSize: 12,
                      lineHeight: 1.52,
                    })}
                  >
                    {evidenceQuote(projection)}
                    <EvidenceLocationFooter filesById={filesById} projection={projection} />
                    {buildNavigationCommandFromEnvelopeEvidenceProjection(projection) ? (
                      <Button
                        aria-label={`Focus evidence ${index + 1} for ${target.fieldLabel} in paper`}
                        onClick={() => target.onEvidence(projection)}
                        size="small"
                        sx={{ fontSize: 9, minHeight: 22, mt: '5px', px: '7px' }}
                        variant="text"
                      >
                        Focus in paper
                      </Button>
                    ) : null}
                  </Box>
                ))}
              </Stack>
              ) : (
              <Box
                sx={(theme) => ({
                  m: '6px 0 12px',
                  p: '11px 12px',
                  border: `1px solid ${theme.palette.divider}`,
                  borderRadius: '4px',
                  backgroundColor: theme.palette.mode === 'light'
                    ? '#f7f9f8'
                    : alpha(theme.palette.common.white, 0.04),
                })}
              >
                <Typography
                  sx={{
                    color: "text.secondary",
                    fontSize: 12
                  }}>
                  No field-specific evidence was recorded for this field.
                </Typography>
              </Box>
              )}

              {target.candidateId && <Box sx={{ my: 1 }}>
                <Button onClick={() => setShowHistory(value => !value)}>{showHistory ? 'Hide validation history' : 'View validation history'}</Button>
                {showHistory && <ValidationHistoryPanel key={target.candidateId} candidateId={target.candidateId} sessionId={target.sessionId} onChanged={onReviewChanged} beforeChange={beforeReviewChange} />}
              </Box>}
              {target.extractorComparison ? (() => {
                const comparison = comparisonPresentation(target.extractorComparison.outcome)
                const extractorValue = formatHorizontalGridValue(target.extractorComparison.value) ?? 'Not available'
                const validatorValue = target.canonicalFieldValue ?? 'Not resolved'

                // The envelope intentionally preserves both stages for auditability.
                // Keep the canonical value primary, show the extractor result here,
                // and use warning emphasis only when the two stages disagree.
                return (
                  <Box
                    aria-label={comparison.heading}
                    data-testid="horizontal-grid-extractor-comparison"
                    sx={(theme) => {
                      const warning = comparison.tone === 'warning'
                      const error = comparison.tone === 'error'
                      const color = warning
                        ? theme.palette.warning.main
                        : error
                          ? theme.palette.error.main
                          : comparison.tone === 'override'
                            ? theme.palette.info.main
                            : theme.palette.success.main

                      return {
                        m: '0 0 12px',
                        p: '11px 12px',
                        border: `1px solid ${alpha(color, theme.palette.mode === 'light' ? 0.5 : 0.68)}`,
                        borderRadius: '5px',
                        backgroundColor: warning
                          ? (theme.palette.mode === 'light' ? '#fff6df' : alpha(theme.palette.warning.main, 0.14))
                          : error
                            ? alpha(theme.palette.error.main, theme.palette.mode === 'light' ? 0.07 : 0.14)
                            : comparison.tone === 'override'
                              ? alpha(theme.palette.info.main, theme.palette.mode === 'light' ? 0.06 : 0.12)
                              : alpha(theme.palette.success.main, theme.palette.mode === 'light' ? 0.06 : 0.12),
                      }
                    }}
                  >
                    <Stack direction="row" spacing="7px" sx={{
                      alignItems: "flex-start"
                    }}>
                      {comparison.tone === 'warning' ? (
                        <PriorityHighRoundedIcon
                          sx={(theme) => ({
                            color: theme.palette.mode === 'dark' ? theme.palette.warning.light : '#8a5b0d',
                            fontSize: 17,
                            mt: '1px',
                          })}
                        />
                      ) : comparison.tone === 'error' ? (
                        <ErrorOutlineRoundedIcon color="error" sx={{ fontSize: 17, mt: '1px' }} />
                      ) : comparison.tone === 'override' ? (
                        <InfoOutlinedIcon color="info" sx={{ fontSize: 17, mt: '1px' }} />
                      ) : (
                        <CheckRoundedIcon color="success" sx={{ fontSize: 17, mt: '1px' }} />
                      )}
                      <Typography sx={{ fontSize: 12, fontWeight: 750, lineHeight: 1.4 }}>
                        {comparison.heading}
                      </Typography>
                    </Stack>
                    <Stack spacing="5px" sx={{ mt: '9px' }}>
                      {target.sourceMention ? (
                        <Box>
                          <Typography
                            sx={{
                              color: "text.secondary",
                              fontSize: 9.5,
                              fontWeight: 700
                            }}>
                            Source context
                          </Typography>
                          <Typography sx={{ fontSize: 12 }}>{target.sourceMention}</Typography>
                        </Box>
                      ) : null}
                      <Box>
                        <Typography
                          sx={{
                            color: "text.secondary",
                            fontSize: 9.5,
                            fontWeight: 700
                          }}>
                          Extractor result
                        </Typography>
                        <Typography sx={{ fontSize: 12 }}>{extractorValue}</Typography>
                      </Box>
                      <Box>
                        <Typography
                          sx={{
                            color: "text.secondary",
                            fontSize: 9.5,
                            fontWeight: 700
                          }}>
                          {target.extractorComparison.outcome === 'overridden'
                            ? 'Curator override'
                            : 'Validator result'}
                        </Typography>
                        <Typography sx={{ fontSize: 12, fontWeight: 700 }}>{validatorValue}</Typography>
                      </Box>
                      <Box>
                        <Typography
                          sx={{
                            color: "text.secondary",
                            fontSize: 9.5,
                            fontWeight: 700
                          }}>
                          Outcome
                        </Typography>
                        <Typography sx={{ fontSize: 12, lineHeight: 1.45 }}>{comparison.outcome}</Typography>
                      </Box>
                    </Stack>
                  </Box>
                );
              })() : null}

              <Box
              sx={(theme) => ({
                border: `1px solid ${theme.palette.divider}`,
                borderRadius: '5px',
                backgroundColor: theme.palette.mode === 'light'
                  ? '#f7f9f8'
                  : alpha(theme.palette.common.white, 0.04),
                p: '11px 12px',
              })}
            >
              <Typography
                sx={{
                  color: "text.secondary",
                  fontSize: 9,
                  fontWeight: 760,
                  letterSpacing: '0.06em',
                  textTransform: 'uppercase'
                }}>
                Resolution
              </Typography>
              {target.resolutionValues.length > 0 ? (
                <Stack
                  data-testid="horizontal-grid-resolution-details"
                  spacing="6px"
                  sx={{ mt: '4px' }}
                >
                  {horizontalGridValidationDetails(target.resolutionValues).map((lines, valueIndex) => (
                    <Box key={`${valueIndex}:${target.resolutionValues[valueIndex]!.value_path}`}>
                      {lines.map((line, lineIndex) => (
                        <Typography key={lineIndex} sx={{ fontSize: 12, lineHeight: 1.45 }}>
                          {line}
                        </Typography>
                      ))}
                    </Box>
                  ))}
                </Stack>
              ) : null}
              {target.canonicalFieldValue && target.validatorResolved ? (
                <Typography sx={{ fontSize: 12.5, fontWeight: 700, lineHeight: 1.45, mt: '4px' }}>
                  {target.fieldLabel} resolved to {target.canonicalFieldValue}.
                </Typography>
              ) : null}

              {target.validationMessages.length > 0 ? (
                <Box sx={{ mt: target.canonicalFieldValue ? '9px' : '4px' }}>
                  <Typography
                    sx={{
                      color: "text.secondary",
                      fontSize: 10,
                      fontWeight: 700,
                      mb: '3px'
                    }}>
                    Validator context
                  </Typography>
                  <Stack component="ul" spacing="4px" sx={{ m: 0, pl: '17px' }}>
                    {target.validationMessages.map((message, index) => (
                      <Typography
                        component="li"
                        key={`${index}:${message}`}
                        sx={{ fontSize: 12, lineHeight: 1.48, pl: '1px' }}
                      >
                        {message}
                      </Typography>
                    ))}
                  </Stack>
                </Box>
              ) : null}

              <Box
                aria-label={`Current status: ${presentation.label}`}
                sx={{
                  alignItems: 'baseline',
                  borderTop: 1,
                  borderColor: 'divider',
                  display: 'flex',
                  flexWrap: 'wrap',
                  gap: '3px 6px',
                  mt: target.validationMessages.length > 0 || target.canonicalFieldValue ? '10px' : 0,
                  pt: target.validationMessages.length > 0 || target.canonicalFieldValue ? '8px' : 0,
                }}
              >
                <Typography
                  sx={{
                    color: "text.secondary",
                    fontSize: 10,
                    fontWeight: 650
                  }}>
                  Current status
                </Typography>
                <Typography
                  data-testid="horizontal-grid-current-status"
                  sx={(theme) => ({
                    color: target.state === 'needs-review'
                      ? (theme.palette.mode === 'dark' ? theme.palette.warning.light : '#8a5b0d')
                      : presentation.color,
                    fontSize: 12,
                    fontWeight: 750,
                  })}
                >
                  {presentation.label}
                </Typography>
              </Box>
              </Box>
            </Box>
          </Paper>
        </ClickAwayListener>
      ) : null}
    </Popper>
  );
}
