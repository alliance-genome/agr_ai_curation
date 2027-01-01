import { useMemo, useState } from 'react'

import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import { Box, Button, ButtonBase, Stack, Typography } from '@mui/material'
import { alpha, type Theme } from '@mui/material/styles'

import { ScientificMarkupText } from '@/features/curation/scientificMarkup'
import type { ValidationCandidateMatch } from '@/features/curation/types'
import { MONO_FONT_FAMILY } from '@/theme'
import {
  formatCandidateMatchPlainText,
  normalizeCandidateMatches,
  type CandidateDisposition,
  type NormalizedCandidateMatch,
} from './candidateMatches'

export const DEFAULT_VISIBLE_CANDIDATE_MATCHES = 5

export interface CandidateMatchListProps {
  candidates: readonly ValidationCandidateMatch[]
  variant: 'readonly' | 'selectable'
  maxVisible?: number
  actionHint?: string
  selectedBadgeLabel?: string
  onSelectCandidate?: (candidate: NormalizedCandidateMatch) => void
  selectedIdentifier?: string | null
  selectedLabel?: string | null
  disabled?: boolean
}

function dispositionBadgeSx(theme: Theme, disposition: CandidateDisposition) {
  const isDark = theme.palette.mode === 'dark'
  if (disposition === 'selected') {
    return {
      backgroundColor: alpha(theme.palette.success.main, isDark ? 0.2 : 0.12),
      color: isDark ? theme.palette.success.light : theme.palette.success.dark,
    }
  }
  if (disposition === 'plausible') {
    return {
      backgroundColor: alpha(theme.palette.info.main, isDark ? 0.22 : 0.12),
      color: isDark ? theme.palette.info.light : theme.palette.info.dark,
    }
  }
  return {
    backgroundColor: alpha(theme.palette.text.secondary, isDark ? 0.18 : 0.1),
    color: theme.palette.text.secondary,
  }
}

function isCandidateSelected(
  candidate: NormalizedCandidateMatch,
  selectedIdentifier: string | null | undefined,
  selectedLabel: string | null | undefined,
): boolean {
  const normId = selectedIdentifier?.trim() || null
  const normLabel = selectedLabel?.trim() || null
  if (candidate.identifier && normId) {
    return candidate.identifier === normId && (!candidate.label || !normLabel || candidate.label === normLabel)
  }
  if (candidate.label && normLabel) {
    return candidate.label === normLabel
  }
  return false
}

export default function CandidateMatchList({
  candidates,
  variant,
  maxVisible = DEFAULT_VISIBLE_CANDIDATE_MATCHES,
  actionHint = 'Click a candidate to pre-fill',
  selectedBadgeLabel = 'Filled',
  onSelectCandidate,
  selectedIdentifier,
  selectedLabel,
  disabled = false,
}: CandidateMatchListProps) {
  const [expanded, setExpanded] = useState(false)
  const [showExcluded, setShowExcluded] = useState(false)

  const normalized = useMemo(() => normalizeCandidateMatches(candidates), [candidates])
  const primary = useMemo(
    () => normalized.filter((item) => item.disposition !== 'excluded'),
    [normalized],
  )
  const excluded = useMemo(
    () => normalized.filter((item) => item.disposition === 'excluded'),
    [normalized],
  )

  if (normalized.length === 0) {
    return null
  }

  const activeList = primary.length > 0 ? primary : excluded
  const hiddenExcluded = primary.length > 0 ? excluded : []
  const visiblePrimary = expanded ? activeList : activeList.slice(0, maxVisible)
  const remainingCount = Math.max(0, activeList.length - visiblePrimary.length)
  const isSelectable = variant === 'selectable' && Boolean(onSelectCandidate)

  const renderCandidateRow = (candidate: NormalizedCandidateMatch) => {
    const selected = isSelectable && isCandidateSelected(candidate, selectedIdentifier, selectedLabel)
    const plainText = formatCandidateMatchPlainText(candidate)
    const showDistinctIdentifier = Boolean(
      candidate.identifier && candidate.identifier !== candidate.label,
    )

    const content = (
      <Stack spacing={0.375} sx={{ minWidth: 0, width: '100%' }}>
        <Stack
          direction="row"
          spacing={0.625}
          useFlexGap
          sx={{ alignItems: 'center', flexWrap: 'wrap', minWidth: 0 }}
        >
          <Typography
            component="span"
            data-slot="candidate-match-label"
            sx={{
              color: candidate.disposition === 'excluded' ? 'text.secondary' : 'text.primary',
              fontSize: '0.78125rem',
              fontWeight: 600,
              lineHeight: 1.3,
              overflowWrap: 'anywhere',
            }}
          >
            {candidate.label
              ? <ScientificMarkupText text={candidate.label} />
              : candidate.identifier}
          </Typography>
          {showDistinctIdentifier ? (
            <Box
              component="span"
              data-slot="candidate-match-identifier"
              sx={(theme) => ({
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                fontWeight: 500,
                lineHeight: 1.3,
                px: '5px',
                py: '1px',
                borderRadius: '4px',
                border: `1px solid ${theme.palette.mode === 'dark'
                  ? alpha(theme.palette.common.white, 0.14)
                  : theme.palette.divider}`,
                backgroundColor: theme.palette.mode === 'dark'
                  ? alpha(theme.palette.common.white, 0.06)
                  : alpha(theme.palette.primary.main, 0.04),
                color: 'text.secondary',
              })}
            >
              {candidate.identifier}
            </Box>
          ) : null}
          {candidate.dispositionLabel ? (
            <Box
              component="span"
              data-slot="candidate-match-disposition"
              sx={(theme) => ({
                ...dispositionBadgeSx(theme, candidate.disposition),
                borderRadius: '4px',
                fontSize: '0.65625rem',
                fontWeight: 600,
                lineHeight: 1.35,
                px: '5px',
                py: '0.5px',
              })}
            >
              {candidate.dispositionLabel}
            </Box>
          ) : null}
          {selected ? (
            <Box
              component="span"
              data-slot="candidate-match-selected"
              sx={{
                alignItems: 'center',
                color: 'primary.main',
                display: 'inline-flex',
                fontSize: '0.6875rem',
                fontWeight: 600,
                gap: 0.25,
                ml: 'auto',
              }}
            >
              <CheckRoundedIcon sx={{ fontSize: 13 }} />
              {selectedBadgeLabel}
            </Box>
          ) : null}
        </Stack>
        {(() => {
          const explanationNotes = candidate.assessments.filter((item) => Boolean(item.explanation))
          if (explanationNotes.length === 0) {
            return null
          }
          return (
            <Stack spacing={0.25}>
              {explanationNotes.map((note, noteIndex) => {
                const showDispositionPrefix =
                  explanationNotes.length > 1
                  && note.dispositionLabel !== null
                  && note.disposition !== candidate.disposition
                const fullText = showDispositionPrefix
                  ? `${note.dispositionLabel}: ${note.explanation}`
                  : note.explanation!
                return (
                  <Typography
                    color="text.secondary"
                    data-slot="candidate-match-reason"
                    key={`${note.disposition}:${noteIndex}:${note.explanation}`}
                    title={fullText}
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
                    {fullText}
                  </Typography>
                )
              })}
            </Stack>
          )
        })()}
      </Stack>
    )

    if (isSelectable && onSelectCandidate) {
      return (
        <ButtonBase
          aria-label={`Use candidate ${plainText}`}
          aria-pressed={selected}
          data-testid={`candidate-match-option-${candidate.identifier ?? candidate.key}`}
          disabled={disabled}
          key={candidate.key}
          onClick={() => onSelectCandidate(candidate)}
          sx={(theme) => ({
            alignItems: 'flex-start',
            borderRadius: '6px',
            border: `1px solid ${selected
              ? theme.palette.primary.main
              : theme.palette.divider}`,
            backgroundColor: selected
              ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.16 : 0.08)
              : theme.palette.background.paper,
            display: 'flex',
            justifyContent: 'flex-start',
            opacity: candidate.disposition === 'excluded' ? 0.78 : 1,
            px: 1.125,
            py: 0.75,
            textAlign: 'left',
            transition: 'border-color 120ms ease, background-color 120ms ease',
            width: '100%',
            '&:hover': {
              borderColor: theme.palette.primary.main,
              backgroundColor: alpha(
                theme.palette.primary.main,
                theme.palette.mode === 'dark' ? 0.14 : 0.06,
              ),
            },
            '&:focus-visible': {
              outline: `2px solid ${theme.palette.primary.main}`,
              outlineOffset: '1px',
            },
          })}
        >
          {content}
        </ButtonBase>
      )
    }

    return (
      <Box
        data-testid={`candidate-match-item-${candidate.identifier ?? candidate.key}`}
        key={candidate.key}
        sx={(theme) => ({
          borderRadius: '6px',
          border: `1px solid ${theme.palette.divider}`,
          backgroundColor: theme.palette.background.paper,
          opacity: candidate.disposition === 'excluded' ? 0.78 : 1,
          px: 1.125,
          py: 0.75,
        })}
      >
        {content}
      </Box>
    )
  }

  return (
    <Box
      data-testid="validator-candidate-matches"
      sx={(theme) => ({
        border: `1px solid ${theme.palette.divider}`,
        borderRadius: '6px',
        backgroundColor: theme.palette.mode === 'light'
          ? '#f8fafd'
          : alpha(theme.palette.common.white, 0.03),
        p: 1.25,
      })}
    >
      <Stack
        direction="row"
        spacing={1}
        sx={{ alignItems: 'baseline', justifyContent: 'space-between', mb: 0.75 }}
      >
        <Typography sx={{ color: 'text.secondary', fontSize: '0.6875rem', fontWeight: 600 }}>
          {primary.length > 0
            ? `Validator candidate matches (${primary.length})`
            : `Excluded candidates (${excluded.length})`}
        </Typography>
        {isSelectable ? (
          <Typography sx={{ color: 'text.secondary', fontSize: '0.65625rem' }}>
            {actionHint}
          </Typography>
        ) : null}
      </Stack>

      <Stack spacing={0.625}>
        {visiblePrimary.map(renderCandidateRow)}
      </Stack>

      {(remainingCount > 0 || expanded || hiddenExcluded.length > 0) ? (
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap', mt: 0.75 }}>
          {remainingCount > 0 ? (
            <Button
              onClick={() => setExpanded(true)}
              size="small"
              sx={{ fontSize: '0.6875rem', minHeight: 22, px: 0.75, py: 0, textTransform: 'none' }}
              variant="text"
            >
              {`Show ${remainingCount} more`}
            </Button>
          ) : expanded && activeList.length > maxVisible ? (
            <Button
              onClick={() => setExpanded(false)}
              size="small"
              sx={{ fontSize: '0.6875rem', minHeight: 22, px: 0.75, py: 0, textTransform: 'none' }}
              variant="text"
            >
              Show fewer
            </Button>
          ) : null}
          {hiddenExcluded.length > 0 ? (
            <Button
              onClick={() => setShowExcluded((current) => !current)}
              size="small"
              sx={{
                color: 'text.secondary',
                fontSize: '0.6875rem',
                minHeight: 22,
                px: 0.75,
                py: 0,
                textTransform: 'none',
              }}
              variant="text"
            >
              {showExcluded
                ? `Hide ${hiddenExcluded.length} excluded`
                : `Show ${hiddenExcluded.length} excluded`}
            </Button>
          ) : null}
        </Stack>
      ) : null}

      {showExcluded && hiddenExcluded.length > 0 ? (
        <Stack spacing={0.625} sx={{ mt: 0.75 }}>
          {hiddenExcluded.map(renderCandidateRow)}
        </Stack>
      ) : null}
    </Box>
  )
}
