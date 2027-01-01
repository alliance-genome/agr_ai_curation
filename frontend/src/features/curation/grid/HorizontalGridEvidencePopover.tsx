import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'

import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import EditOutlinedIcon from '@mui/icons-material/EditOutlined'
import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined'
import PriorityHighRoundedIcon from '@mui/icons-material/PriorityHighRounded'
import UndoOutlinedIcon from '@mui/icons-material/UndoOutlined'
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Paper,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import { fileDisplayLabel, type ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { buildNavigationCommandFromEnvelopeEvidenceProjection } from '@/features/curation/evidence'
import type { FieldStateKind } from '@/features/curation/editor/fieldState'
import type {
  CurationCandidateStatus,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeReviewResolvedValue,
  ValidationCandidateMatch,
} from '@/features/curation/types'
import {
  formatHorizontalGridValue,
  horizontalGridResolvedStatusLabel,
  horizontalGridValidationDetails,
} from './horizontalGridFormatting'
import {
  ScientificMarkupText,
  stripScientificMarkup,
} from '@/features/curation/scientificMarkup'
import type { HorizontalGridExtractorComparison } from './horizontalGridModel'
import CandidateMatchList from './CandidateMatchList'
import RevalidationControls from './RevalidationControls'
import ValidationHistoryPanel from './ValidationHistoryPanel'

export type InspectorTabKey = 'evidence' | 'validation' | 'history'

export interface InspectorFieldOption {
  key: string
  label: string
  state: FieldStateKind | null
  active: boolean
  onSelect: () => void
}

export interface HorizontalGridEvidencePopoverTarget {
  scope?: 'record' | 'field' | 'context'
  sessionId?: string
  candidateId?: string
  anchorEl?: HTMLElement | null
  canonicalFieldValue: string | null
  extractorComparison: HorizontalGridExtractorComparison | null
  fieldLabel: string
  fieldValue: string
  onEvidence: (projection: DomainEnvelopeEvidenceAnchorProjection) => void
  projections: readonly DomainEnvelopeEvidenceAnchorProjection[]
  projectionLabels?: Readonly<Record<string, string>>
  resolutionValues: readonly DomainEnvelopeReviewResolvedValue[]
  sourceMention: string | null
  state: FieldStateKind | null
  curatorOverride?: boolean
  validatorResolved: boolean
  validationMessages: readonly string[]
  candidateMatches?: readonly ValidationCandidateMatch[]
  recordTitle?: string
  recordSubtitle?: string | null
  recordRationale?: string | null
  candidateStatus?: CurationCandidateStatus
  canAccept?: boolean
  decisionPending?: boolean
  onAccept?: () => void
  onReject?: () => void
  initialTab?: InspectorTabKey
  tabRequestId?: number
  fields?: readonly InspectorFieldOption[]
  canEdit?: boolean
  onEdit?: () => void
  canRemoveOverride?: boolean
  onRemoveOverride?: () => void
  isSaving?: boolean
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
          fontSize: '0.6875rem',
          minWidth: 0,
          mt: 0.75,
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
        fontSize: '0.6875rem',
        mt: 0.75,
      }}
    >
      {text}
    </Typography>
  )
}

function statePresentation(
  state: FieldStateKind | null,
  options: {
    isRecordScope?: boolean
    curatorOverride?: boolean
    extractorComparisonOutcome?: HorizontalGridExtractorComparison['outcome'] | null
    candidateStatus?: CurationCandidateStatus
  } = {},
) {
  const {
    isRecordScope = false,
    curatorOverride = false,
    extractorComparisonOutcome,
    candidateStatus,
  } = options
  if (state === 'resolved') {
    return {
      color: 'success.main',
      icon: <CheckRoundedIcon />,
      label: horizontalGridResolvedStatusLabel({
        curatorOverride,
        extractorComparisonOutcome,
        candidateStatus,
      }),
    }
  }
  if (state === 'needs-review') {
    return { color: 'warning.main', icon: <PriorityHighRoundedIcon />, label: 'Needs review' }
  }
  if (state === 'ai-unconfirmed') {
    return { color: 'error.main', icon: <ErrorOutlineRoundedIcon />, label: 'Not validated' }
  }
  if (isRecordScope) {
    return { color: 'text.secondary', icon: <InfoOutlinedIcon />, label: 'Not validated' }
  }
  return { color: 'text.secondary', icon: <InfoOutlinedIcon />, label: 'Context evidence' }
}

function candidateDecisionLabel(status: CurationCandidateStatus | undefined): {
  label: string
  color: string
} | null {
  if (!status) {
    return null
  }
  if (status === 'accepted') {
    return { label: 'Accepted', color: 'success.main' }
  }
  if (status === 'rejected') {
    return { label: 'Rejected', color: 'error.main' }
  }
  return { label: 'Pending review', color: 'text.secondary' }
}

const INSPECTOR_TABS: ReadonlyArray<{ key: InspectorTabKey; label: string }> = [
  { key: 'evidence', label: 'Evidence' },
  { key: 'validation', label: 'Validation & Edit' },
  { key: 'history', label: 'History' },
]

export default function HorizontalGridEvidencePopover({
  documentFiles,
  onReviewChanged,
  beforeReviewChange,
  onClose,
  target,
}: HorizontalGridEvidencePopoverProps) {
  const titleId = useId()
  const filesById = useMemo(
    () => new Map(documentFiles.map((file) => [file.file_id, file])),
    [documentFiles],
  )
  const [activeTab, setActiveTab] = useState<InspectorTabKey>(target?.initialTab ?? 'evidence')
  const lastTabRequestIdRef = useRef<number | undefined>(target?.tabRequestId)
  const wasOpenRef = useRef(false)
  const closeButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    const isOpen = target !== null
    if (!isOpen) {
      wasOpenRef.current = false
      lastTabRequestIdRef.current = undefined
      return
    }

    const justOpened = !wasOpenRef.current
    const explicitTabRequest =
      target.tabRequestId !== undefined
      && target.tabRequestId !== lastTabRequestIdRef.current

    if (justOpened) {
      setActiveTab(target.initialTab ?? 'evidence')
      closeButtonRef.current?.focus()
    } else if (explicitTabRequest && target.initialTab) {
      setActiveTab(target.initialTab)
    }

    if (!target.candidateId) {
      setActiveTab((current) => (current === 'history' ? 'evidence' : current))
    }

    wasOpenRef.current = true
    lastTabRequestIdRef.current = target.tabRequestId
  }, [target])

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
      if (event.key !== 'Escape' || event.defaultPrevented) {
        return
      }
      if (
        document.querySelector(
          '[role="dialog"]:not([data-testid="horizontal-grid-evidence-popover"]), [role="menu"], [role="listbox"]',
        )
      ) {
        return
      }
      event.stopPropagation()
      handleClose()
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [handleClose, target])

  if (!target) {
    return null
  }

  const isRecordScope = target.scope === 'record'
  const recordTitleRaw = target.recordTitle ?? target.fieldValue
  const headerTitlePlain = isRecordScope
    ? stripScientificMarkup(recordTitleRaw)
    : `${target.fieldLabel}: ${stripScientificMarkup(target.fieldValue)}`
  const headerEyebrow = isRecordScope
    ? (target.recordSubtitle ? `Record · ${target.recordSubtitle}` : 'Record')
    : (target.recordTitle
        ? `${target.recordTitle}${target.recordSubtitle ? ` · ${target.recordSubtitle}` : ''}`
        : null)
  const headerEyebrowPlain = headerEyebrow ? stripScientificMarkup(headerEyebrow) : null
  const presentation = statePresentation(target.state ?? null, {
    isRecordScope,
    curatorOverride: target.curatorOverride,
    extractorComparisonOutcome: target.extractorComparison?.outcome,
    candidateStatus: target.candidateStatus,
  })
  const decisionMeta = candidateDecisionLabel(target.candidateStatus)
  const showHistoryTab = Boolean(target.candidateId)

  const rationaleSection = target.recordRationale ? (
    <Box
      data-testid="inspector-record-rationale"
      sx={(theme) => ({
        p: 1.25,
        border: `1px solid ${theme.palette.divider}`,
        borderRadius: '6px',
        backgroundColor: theme.palette.mode === 'light'
          ? '#f8fafd'
          : alpha(theme.palette.common.white, 0.03),
      })}
    >
      <Typography sx={{ fontSize: '0.6875rem', fontWeight: 600, color: 'text.secondary', mb: 0.5 }}>
        Extractor rationale
      </Typography>
      <Typography
        sx={{
          fontSize: '0.8125rem',
          lineHeight: 1.5,
          color: 'text.primary',
          overflowWrap: 'anywhere',
          whiteSpace: 'pre-wrap',
        }}
      >
        {target.recordRationale}
      </Typography>
    </Box>
  ) : null

  return (
    <Paper
      aria-labelledby={titleId}
      aria-modal="false"
      component="aside"
      data-testid="horizontal-grid-evidence-popover"
      elevation={0}
      role="dialog"
      sx={(theme) => ({
        position: 'absolute',
        top: 0,
        right: 0,
        bottom: 0,
        width: 420,
        maxWidth: '92%',
        zIndex: 20,
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
        borderLeft: `1px solid ${theme.palette.divider}`,
        borderRadius: 0,
        backgroundColor: theme.palette.background.paper,
        boxShadow: theme.palette.mode === 'dark'
          ? '-12px 0 36px rgba(0, 0, 0, 0.55)'
          : '-10px 0 30px rgba(15, 23, 42, 0.14)',
      })}
    >
      {/* Inspector Header */}
      <Stack
        spacing={1}
        sx={(theme) => ({
          px: 1.75,
          pt: 1.5,
          pb: 1.25,
          borderBottom: `1px solid ${theme.palette.divider}`,
          flexShrink: 0,
        })}
      >
        <Stack direction="row" spacing={1} sx={{ alignItems: 'flex-start', justifyContent: 'space-between' }}>
          <Stack spacing={0.25} sx={{ minWidth: 0, flex: 1 }}>
            {headerEyebrow ? (
              <Typography
                noWrap
                title={headerEyebrowPlain ?? undefined}
                sx={{
                  fontSize: '0.6875rem',
                  fontWeight: 500,
                  color: 'text.secondary',
                }}
              >
                <ScientificMarkupText text={headerEyebrow} />
              </Typography>
            ) : null}
            <Typography
              id={titleId}
              title={headerTitlePlain}
              sx={{
                fontSize: '0.9375rem',
                fontWeight: 600,
                lineHeight: 1.3,
                color: 'text.primary',
                overflowWrap: 'anywhere',
                display: '-webkit-box',
                overflow: 'hidden',
                WebkitBoxOrient: 'vertical',
                WebkitLineClamp: 2,
              }}
            >
              {isRecordScope ? (
                <ScientificMarkupText text={recordTitleRaw} />
              ) : (
                <>
                  {target.fieldLabel}: <ScientificMarkupText text={target.fieldValue} />
                </>
              )}
            </Typography>
          </Stack>

          <IconButton
            aria-label="Close evidence details"
            onClick={handleClose}
            ref={closeButtonRef}
            size="small"
            sx={{
              width: 28,
              height: 28,
              flexShrink: 0,
              color: 'text.secondary',
            }}
          >
            <CloseRoundedIcon sx={{ fontSize: 18 }} />
          </IconButton>
        </Stack>

        {/* Field Selector Chips */}
        {target.fields && target.fields.length > 0 ? (
          <Stack
            aria-label="Inspect record fields"
            direction="row"
            spacing={0.625}
            useFlexGap
            sx={{
              flexWrap: 'wrap',
              maxHeight: 72,
              overflowY: 'auto',
              scrollbarWidth: 'thin',
            }}
          >
            {target.fields.map((fieldOption) => (
              <ButtonBase
                aria-pressed={fieldOption.active}
                key={fieldOption.key}
                onClick={fieldOption.onSelect}
                sx={(theme) => ({
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 0.5,
                  height: 24,
                  px: 1,
                  borderRadius: '5px',
                  border: `1px solid ${fieldOption.active ? theme.palette.primary.main : theme.palette.divider}`,
                  backgroundColor: fieldOption.active
                    ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.18 : 0.1)
                    : 'transparent',
                  color: fieldOption.active ? theme.palette.primary.main : theme.palette.text.secondary,
                  fontSize: '0.6875rem',
                  fontWeight: 500,
                  '&:hover': {
                    color: fieldOption.active ? theme.palette.primary.main : theme.palette.text.primary,
                    borderColor: fieldOption.active ? theme.palette.primary.main : alpha(theme.palette.text.primary, 0.3),
                  },
                })}
              >
                {fieldOption.state === 'needs-review' || fieldOption.state === 'ai-unconfirmed' ? (
                  <Box
                    aria-hidden
                    component="span"
                    sx={{
                      width: 6,
                      height: 6,
                      borderRadius: '50%',
                      backgroundColor: fieldOption.state === 'needs-review' ? 'warning.main' : 'error.main',
                    }}
                  />
                ) : null}
                <span>{fieldOption.label}</span>
              </ButtonBase>
            ))}
          </Stack>
        ) : null}

        {/* Authoritative decision status & Accept / Reject controls */}
        {decisionMeta || target.onAccept || target.onReject ? (
          <Stack
            direction="row"
            spacing={1}
            sx={{ alignItems: 'center', justifyContent: 'space-between', pt: 0.25 }}
          >
            {decisionMeta ? (
              <Typography
                data-testid="inspector-decision-status"
                sx={{
                  fontSize: '0.75rem',
                  fontWeight: 500,
                  color: decisionMeta.color,
                }}
              >
                {decisionMeta.label}
              </Typography>
            ) : <Box />}

            <Stack direction="row" spacing={0.75}>
              {target.onAccept ? (
                <Button
                  color="success"
                  disabled={target.decisionPending || !target.canAccept}
                  onClick={target.onAccept}
                  size="small"
                  startIcon={<CheckRoundedIcon sx={{ fontSize: 14 }} />}
                  variant={target.candidateStatus === 'accepted' ? 'contained' : 'outlined'}
                  sx={{
                    height: 26,
                    px: 1,
                    borderRadius: '5px',
                    fontSize: '0.6875rem',
                    fontWeight: 500,
                    textTransform: 'none',
                  }}
                >
                  Accept
                </Button>
              ) : null}
              {target.onReject ? (
                <Button
                  color="error"
                  disabled={target.decisionPending || target.candidateStatus === 'rejected'}
                  onClick={target.onReject}
                  size="small"
                  startIcon={<CloseRoundedIcon sx={{ fontSize: 14 }} />}
                  variant={target.candidateStatus === 'rejected' ? 'contained' : 'outlined'}
                  sx={{
                    height: 26,
                    px: 1,
                    borderRadius: '5px',
                    fontSize: '0.6875rem',
                    fontWeight: 500,
                    textTransform: 'none',
                  }}
                >
                  Reject
                </Button>
              ) : null}
            </Stack>
          </Stack>
        ) : null}
      </Stack>

      {/* 3 Clean Underline Tabs */}
      <Stack
        aria-label="Inspector sections"
        direction="row"
        role="tablist"
        spacing={2}
        sx={(theme) => ({
          px: 1.75,
          borderBottom: `1px solid ${theme.palette.divider}`,
          backgroundColor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.common.white, 0.025)
            : '#f8fafd',
          flexShrink: 0,
        })}
      >
        {INSPECTOR_TABS.filter((tab) => tab.key !== 'history' || showHistoryTab).map((tab) => {
          const isSelected = activeTab === tab.key
          return (
            <ButtonBase
              aria-selected={isSelected}
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              role="tab"
              sx={(theme) => ({
                py: 1,
                fontSize: '0.75rem',
                fontWeight: 500,
                color: isSelected ? theme.palette.primary.main : theme.palette.text.secondary,
                borderBottom: '2px solid',
                borderBottomColor: isSelected ? theme.palette.primary.main : 'transparent',
                mb: '-1px',
                '&:hover': {
                  color: isSelected ? theme.palette.primary.main : theme.palette.text.primary,
                },
              })}
            >
              {tab.label}
            </ButtonBase>
          )
        })}
      </Stack>

      {/* Scrollable Inspector Body */}
      <Box
        data-testid="horizontal-grid-evidence-scroll-region"
        sx={{
          flex: 1,
          minHeight: 0,
          overflowY: 'auto',
          overscrollBehavior: 'contain',
          p: 1.75,
          scrollbarWidth: 'thin',
          display: 'flex',
          flexDirection: 'column',
          gap: 1.5,
        }}
      >
        {/* TAB 1: EVIDENCE */}
        {activeTab === 'evidence' ? (
          <>
            {isRecordScope ? rationaleSection : null}

            <Stack spacing={1}>
              <Typography
                sx={{
                  fontSize: '0.6875rem',
                  fontWeight: 600,
                  color: 'text.secondary',
                }}
              >
                {target.projections.length > 0
                  ? (isRecordScope ? 'Record evidence from the paper' : 'Highlighted passage from the paper')
                  : (isRecordScope ? 'Record evidence' : 'Field-specific evidence')}
              </Typography>
              {target.projections.length > 0 ? (
                <Stack spacing={1}>
                  {target.projections.map((projection, index) => {
                    const projectionLabel = target.projectionLabels?.[projection.anchor_id] ?? null
                    return (
                      <Box
                        component="blockquote"
                        key={projection.anchor_id}
                        sx={(theme) => ({
                          m: 0,
                          minWidth: 0,
                          p: 1.25,
                          borderLeft: `3px solid ${theme.palette.warning.main}`,
                          borderRadius: '0 6px 6px 0',
                          backgroundColor: theme.palette.mode === 'light'
                            ? '#fff8e1'
                            : alpha(theme.palette.warning.main, 0.12),
                          color: 'text.primary',
                          fontSize: '0.8125rem',
                          lineHeight: 1.5,
                        })}
                      >
                        {projectionLabel ? (
                          <Typography
                            data-testid="evidence-projection-source"
                            sx={{
                              color: 'text.secondary',
                              fontSize: '0.6875rem',
                              fontWeight: 600,
                              mb: 0.5,
                            }}
                          >
                            {projectionLabel}
                          </Typography>
                        ) : null}
                        {evidenceQuote(projection)}
                        <EvidenceLocationFooter filesById={filesById} projection={projection} />
                        {buildNavigationCommandFromEnvelopeEvidenceProjection(projection) ? (
                          <Button
                            aria-label={`Focus evidence ${index + 1} for ${projectionLabel ?? target.fieldLabel} in paper`}
                            onClick={() => target.onEvidence(projection)}
                            size="small"
                            sx={{
                              fontSize: '0.6875rem',
                              fontWeight: 500,
                              minHeight: 24,
                              mt: 0.75,
                              px: 1,
                              textTransform: 'none',
                            }}
                            variant="outlined"
                          >
                            Focus in paper
                          </Button>
                        ) : null}
                      </Box>
                    )
                  })}
                </Stack>
              ) : (
                <Box
                  sx={(theme) => ({
                    p: 1.25,
                    border: `1px solid ${theme.palette.divider}`,
                    borderRadius: '6px',
                    backgroundColor: theme.palette.mode === 'light'
                      ? '#f8fafd'
                      : alpha(theme.palette.common.white, 0.03),
                  })}
                >
                  <Typography sx={{ color: 'text.secondary', fontSize: '0.75rem' }}>
                    {isRecordScope
                      ? 'No evidence passages were recorded for this record.'
                      : 'No field-specific evidence was recorded for this field.'}
                  </Typography>
                </Box>
              )}
            </Stack>

            {!isRecordScope ? rationaleSection : null}
          </>
        ) : null}

        {/* TAB 2: VALIDATION & EDIT */}
        {activeTab === 'validation' ? (
          <>
            {target.extractorComparison ? (() => {
              const comparison = comparisonPresentation(target.extractorComparison.outcome)
              const extractorValue = formatHorizontalGridValue(target.extractorComparison.value) ?? 'Not available'
              const validatorValue = target.canonicalFieldValue ?? 'Not resolved'

              return (
                <Box
                  aria-label={comparison.heading}
                  data-testid="horizontal-grid-extractor-comparison"
                  sx={(theme) => {
                    const color = comparison.tone === 'warning'
                      ? theme.palette.warning.main
                      : comparison.tone === 'error'
                        ? theme.palette.error.main
                        : comparison.tone === 'override'
                          ? theme.palette.info.main
                          : theme.palette.success.main

                    return {
                      p: 1.25,
                      border: `1px solid ${alpha(color, 0.45)}`,
                      borderRadius: '6px',
                      backgroundColor: alpha(color, theme.palette.mode === 'dark' ? 0.12 : 0.07),
                    }
                  }}
                >
                  <Stack direction="row" spacing={0.75} sx={{ alignItems: 'flex-start', mb: 1 }}>
                    {comparison.tone === 'warning' ? (
                      <PriorityHighRoundedIcon color="warning" sx={{ fontSize: 16, mt: '1px' }} />
                    ) : comparison.tone === 'error' ? (
                      <ErrorOutlineRoundedIcon color="error" sx={{ fontSize: 16, mt: '1px' }} />
                    ) : comparison.tone === 'override' ? (
                      <InfoOutlinedIcon color="info" sx={{ fontSize: 16, mt: '1px' }} />
                    ) : (
                      <CheckRoundedIcon color="success" sx={{ fontSize: 16, mt: '1px' }} />
                    )}
                    <Typography sx={{ fontSize: '0.75rem', fontWeight: 600, lineHeight: 1.4 }}>
                      {comparison.heading}
                    </Typography>
                  </Stack>

                  {/* Side-by-side comparison grid */}
                  <Box
                    sx={{
                      display: 'grid',
                      gridTemplateColumns: '1fr 1fr',
                      gap: 1,
                      mb: 1,
                    }}
                  >
                    <Box
                      sx={(theme) => ({
                        p: 1,
                        borderRadius: '6px',
                        border: `1px solid ${theme.palette.divider}`,
                        backgroundColor: theme.palette.background.paper,
                      })}
                    >
                      <Typography sx={{ fontSize: '0.6875rem', color: 'text.secondary', mb: 0.25 }}>
                        Extractor result
                      </Typography>
                      <Typography sx={{ fontSize: '0.8125rem', fontWeight: 500, overflowWrap: 'anywhere' }}>
                        {extractorValue}
                      </Typography>
                    </Box>
                    <Box
                      sx={(theme) => ({
                        p: 1,
                        borderRadius: '6px',
                        border: `1px solid ${theme.palette.divider}`,
                        backgroundColor: theme.palette.background.paper,
                      })}
                    >
                      <Typography sx={{ fontSize: '0.6875rem', color: 'text.secondary', mb: 0.25 }}>
                        {target.extractorComparison.outcome === 'overridden'
                          ? 'Curator override'
                          : 'Validator result'}
                      </Typography>
                      <Typography sx={{ fontSize: '0.8125rem', fontWeight: 600, overflowWrap: 'anywhere' }}>
                        {validatorValue}
                      </Typography>
                    </Box>
                  </Box>

                  {target.sourceMention ? (
                    <Typography sx={{ fontSize: '0.6875rem', color: 'text.secondary', mb: 0.5 }}>
                      Source context: <Box component="span" sx={{ color: 'text.primary' }}>{target.sourceMention}</Box>
                    </Typography>
                  ) : null}
                  <Typography sx={{ fontSize: '0.75rem', color: 'text.secondary', lineHeight: 1.45 }}>
                    {comparison.outcome}
                  </Typography>
                </Box>
              )
            })() : null}

            {/* Resolution Details & Current Status */}
            <Box
              sx={(theme) => ({
                border: `1px solid ${theme.palette.divider}`,
                borderRadius: '6px',
                backgroundColor: theme.palette.mode === 'light'
                  ? '#f8fafd'
                  : alpha(theme.palette.common.white, 0.03),
                p: 1.25,
              })}
            >
              <Typography sx={{ color: 'text.secondary', fontSize: '0.6875rem', fontWeight: 600, mb: 0.75 }}>
                Resolution
              </Typography>
              {target.resolutionValues.length > 0 ? (
                <Stack data-testid="horizontal-grid-resolution-details" spacing={0.75} sx={{ mb: 1 }}>
                  {horizontalGridValidationDetails(target.resolutionValues).map((lines, valueIndex) => (
                    <Box key={`${valueIndex}:${target.resolutionValues[valueIndex]!.value_path}`}>
                      {lines.map((line, lineIndex) => (
                        <Typography key={lineIndex} sx={{ fontSize: '0.75rem', lineHeight: 1.45 }}>
                          {line}
                        </Typography>
                      ))}
                    </Box>
                  ))}
                </Stack>
              ) : null}
              {target.canonicalFieldValue && target.validatorResolved ? (
                <Typography sx={{ fontSize: '0.8125rem', fontWeight: 600, lineHeight: 1.45, mb: 1 }}>
                  {target.fieldLabel} resolved to {target.canonicalFieldValue}.
                </Typography>
              ) : null}
              {target.validationMessages.length > 0 ? (
                <Box sx={{ mb: 1 }}>
                  <Typography sx={{ color: 'text.secondary', fontSize: '0.6875rem', fontWeight: 600, mb: 0.5 }}>
                    Validator context
                  </Typography>
                  <Stack component="ul" spacing={0.5} sx={{ m: 0, pl: 2 }}>
                    {target.validationMessages.map((message, index) => (
                      <Typography component="li" key={`${index}:${message}`} sx={{ fontSize: '0.75rem', lineHeight: 1.45 }}>
                        {message}
                      </Typography>
                    ))}
                  </Stack>
                </Box>
              ) : null}

              <Stack
                aria-label={`Current status: ${presentation.label}`}
                direction="row"
                spacing={0.75}
                sx={{
                  alignItems: 'baseline',
                  borderTop: 1,
                  borderColor: 'divider',
                  pt: 1,
                }}
              >
                <Typography sx={{ color: 'text.secondary', fontSize: '0.6875rem', fontWeight: 500 }}>
                  Current status
                </Typography>
                <Typography
                  data-testid="horizontal-grid-current-status"
                  sx={(theme) => ({
                    color: target.state === 'needs-review'
                      ? (theme.palette.mode === 'dark' ? theme.palette.warning.light : '#8a5b0d')
                      : presentation.color,
                    fontSize: '0.75rem',
                    fontWeight: 600,
                  })}
                >
                  {presentation.label}
                </Typography>
              </Stack>
            </Box>

            {/* Validator candidate matches for unresolved fields/records */}
            {target.state !== 'resolved' && target.candidateMatches && target.candidateMatches.length > 0 ? (
              <CandidateMatchList
                candidates={target.candidateMatches}
                key={`${target.candidateId ?? 'none'}:${target.scope ?? 'field'}:${target.fieldLabel}`}
                variant="readonly"
              />
            ) : null}

            {/* Edit / Override Actions */}
            {target.canEdit || target.canRemoveOverride ? (
              <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
                {target.canEdit && target.onEdit ? (
                  <Button
                    disabled={target.isSaving}
                    onClick={target.onEdit}
                    size="small"
                    startIcon={<EditOutlinedIcon sx={{ fontSize: 15 }} />}
                    variant="outlined"
                    sx={{
                      height: 30,
                      fontSize: '0.75rem',
                      fontWeight: 500,
                      textTransform: 'none',
                    }}
                  >
                    Edit / override field
                  </Button>
                ) : null}
                {target.canRemoveOverride && target.onRemoveOverride ? (
                  <Button
                    color="warning"
                    disabled={target.isSaving}
                    onClick={target.onRemoveOverride}
                    size="small"
                    startIcon={<UndoOutlinedIcon sx={{ fontSize: 15 }} />}
                    variant="outlined"
                    sx={{
                      height: 30,
                      fontSize: '0.75rem',
                      fontWeight: 500,
                      textTransform: 'none',
                    }}
                  >
                    Undo override
                  </Button>
                ) : null}
              </Stack>
            ) : null}

            {/* Single-record revalidation controls */}
            {target.sessionId && target.candidateId ? (
              <Box
                sx={(theme) => ({
                  border: `1px solid ${theme.palette.divider}`,
                  borderRadius: '6px',
                  p: 1.25,
                })}
              >
                <RevalidationControls
                  beforeChange={beforeReviewChange}
                  candidateId={target.candidateId}
                  key={`${target.sessionId}:${target.candidateId}`}
                  sessionId={target.sessionId}
                />
              </Box>
            ) : null}
          </>
        ) : null}

        {/* TAB 3: HISTORY */}
        {activeTab === 'history' && target.candidateId ? (
          <ValidationHistoryPanel
            beforeChange={beforeReviewChange}
            candidateId={target.candidateId}
            key={target.candidateId}
            onChanged={onReviewChanged}
            sessionId={target.sessionId}
          />
        ) : null}
      </Box>
    </Paper>
  )
}
