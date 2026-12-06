import type { Theme } from '@mui/material/styles'
import { alpha } from '@mui/material/styles'
import { format, formatDistanceToNow } from 'date-fns'

import type {
  CurationAdapterRef,
  CurationEvidenceSummary,
  CurationSessionStats,
  CurationSessionStatus,
  CurationSessionSummary,
  CurationValidationSummary,
} from '../types'

export interface InventoryFilterOption {
  key: string
  label: string
  colorToken?: string | null
}

export interface StatusVisualTokens {
  dotColor: string
  textColor: string
  backgroundColor: string
  borderColor: string
}

export interface AdapterTagTokens {
  textColor: string
  backgroundColor: string
  borderColor: string
}

interface ValidationBuckets {
  success: number
  warning: number
  error: number
  neutral: number
  total: number
}

const STATUS_LABELS: Record<CurationSessionStatus, string> = {
  new: 'New',
  in_progress: 'In Progress',
  paused: 'Paused',
  ready_for_submission: 'Ready',
  submitted: 'Submitted',
  rejected: 'Rejected',
}

export const STATUS_FILTER_ORDER: CurationSessionStatus[] = [
  'new',
  'in_progress',
  'ready_for_submission',
  'submitted',
  'paused',
  'rejected',
]

export function getStatusLabel(status: CurationSessionStatus): string {
  return STATUS_LABELS[status]
}

export function getStatusCount(
  status: CurationSessionStatus,
  stats?: CurationSessionStats
): number | undefined {
  if (!stats) {
    return undefined
  }

  switch (status) {
    case 'new':
      return stats.new_sessions
    case 'in_progress':
      return stats.in_progress_sessions
    case 'ready_for_submission':
      return stats.ready_for_submission_sessions
    case 'submitted':
      return stats.submitted_sessions
    case 'paused':
      return stats.paused_sessions
    case 'rejected':
      return stats.rejected_sessions
    default:
      return undefined
  }
}

export function getStatusVisualTokens(
  theme: Theme,
  status: CurationSessionStatus
): StatusVisualTokens {
  const isDark = theme.palette.mode === 'dark'

  const resolvePaletteTone = (
    paletteKey: 'primary' | 'warning' | 'info' | 'success' | 'error'
  ): StatusVisualTokens => {
    const tone = theme.palette[paletteKey]
    return {
      dotColor: tone.main,
      textColor: isDark ? tone.light : tone.dark,
      backgroundColor: alpha(tone.main, isDark ? 0.16 : 0.1),
      borderColor: alpha(tone.main, isDark ? 0.34 : 0.3),
    }
  }

  switch (status) {
    case 'new':
      return resolvePaletteTone('primary')
    case 'in_progress':
      return resolvePaletteTone('warning')
    case 'ready_for_submission':
      return resolvePaletteTone('info')
    case 'submitted':
      return resolvePaletteTone('success')
    case 'rejected':
      return resolvePaletteTone('error')
    case 'paused':
    default:
      return {
        dotColor: theme.palette.text.secondary,
        textColor: theme.palette.text.secondary,
        backgroundColor: alpha(theme.palette.text.primary, isDark ? 0.1 : 0.06),
        borderColor: alpha(theme.palette.text.primary, isDark ? 0.24 : 0.2),
      }
  }
}

export function getAdapterLabel(adapter: CurationAdapterRef): string {
  return adapter.display_label || adapter.adapter_key
}

export function getAdapterChipColor(
  adapter: Pick<CurationAdapterRef, 'color_token' | 'metadata'>
): 'primary' | 'secondary' | 'info' | 'success' | 'warning' | 'error' {
  const metadataColorToken =
    typeof adapter.metadata?.color_token === 'string'
      ? adapter.metadata.color_token
      : null
  const normalizedToken = (adapter.color_token || metadataColorToken || '').trim().toLowerCase()

  switch (normalizedToken) {
    case 'purple':
    case 'indigo':
      return 'secondary'
    case 'cyan':
    case 'teal':
    case 'sky':
      return 'info'
    case 'green':
    case 'emerald':
      return 'success'
    case 'yellow':
    case 'amber':
    case 'orange':
      return 'warning'
    case 'red':
    case 'rose':
      return 'error'
    case 'blue':
      return 'primary'
    default:
      return 'primary'
  }
}

export function getAdapterTagTokens(
  theme: Theme,
  adapter: Pick<CurationAdapterRef, 'color_token' | 'metadata'>
): AdapterTagTokens {
  const isDark = theme.palette.mode === 'dark'
  const paletteKey = getAdapterChipColor(adapter)
  const tone = theme.palette[paletteKey]

  return {
    textColor: isDark ? tone.light : tone.dark,
    backgroundColor: alpha(tone.main, isDark ? 0.14 : 0.09),
    borderColor: alpha(tone.main, isDark ? 0.3 : 0.26),
  }
}

export function getDocumentIdentifierLine(
  session: Pick<CurationSessionSummary, 'document' | 'flow_run_id'>,
  options?: { nested?: boolean }
): string {
  const docParts: string[] = []

  if (session.document.pmid) {
    docParts.push(`PMID:${session.document.pmid}`)
  }

  if (session.document.reference_curie) {
    docParts.push(session.document.reference_curie)
  } else if (session.document.doi && !session.document.pmid) {
    docParts.push(`DOI:${session.document.doi}`)
  }

  if (docParts.length === 0 && session.document.filename) {
    docParts.push(session.document.filename)
  }

  if (docParts.length === 0) {
    docParts.push(session.document.document_id)
  }

  if (options?.nested && session.flow_run_id) {
    return [`Flow ${session.flow_run_id}`, ...docParts].join(' · ')
  }

  return docParts.join(' · ')
}

export function formatNumber(value: number): string {
  return new Intl.NumberFormat('en-US').format(value)
}

function parseValidDate(value?: string | null): Date | null {
  if (!value) {
    return null
  }

  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? null : parsed
}

export function formatSessionDate(value?: string | null): string {
  const parsed = parseValidDate(value)
  if (!parsed) {
    return 'Not available'
  }

  return format(parsed, 'MMM d, yyyy')
}

export function formatSessionTimestamp(value?: string | null): string {
  const parsed = parseValidDate(value)
  if (!parsed) {
    return 'Not available'
  }

  return format(parsed, 'MMM d, yyyy, h:mm a')
}

export function formatRelativeTimestamp(value?: string | null): string {
  const parsed = parseValidDate(value)
  if (!parsed) {
    return 'Not started'
  }

  return formatDistanceToNow(parsed, { addSuffix: true })
}

export function getValidationBuckets(
  validation?: CurationValidationSummary | null
): ValidationBuckets {
  if (!validation) {
    return {
      success: 0,
      warning: 0,
      error: 0,
      neutral: 0,
      total: 0,
    }
  }

  const success = validation.counts.validated
  const warning = validation.counts.ambiguous + validation.counts.conflict + validation.counts.unresolved
  const error = validation.counts.not_found + validation.counts.invalid_format
  const neutral = validation.counts.skipped + validation.counts.overridden

  return {
    success,
    warning,
    error,
    neutral,
    total: success + warning + error + neutral,
  }
}

export function getValidationLabel(validation?: CurationValidationSummary | null): string {
  if (!validation) {
    return 'Not checked'
  }

  if (validation.state === 'pending') {
    return 'Pending'
  }

  if (validation.state === 'failed') {
    return 'Check failed'
  }

  const buckets = getValidationBuckets(validation)
  const parts: string[] = []

  if (buckets.success > 0) {
    parts.push(`${buckets.success} valid`)
  }
  if (buckets.warning > 0) {
    parts.push(`${buckets.warning} warn`)
  }
  if (buckets.error > 0) {
    parts.push(`${buckets.error} error`)
  }
  if (buckets.neutral > 0) {
    parts.push(`${buckets.neutral} skipped`)
  }

  return parts.join(' · ') || 'No checks'
}

export function getEvidenceLabel(evidence?: CurationEvidenceSummary | null): string {
  if (!evidence) {
    return 'No evidence'
  }

  return `${evidence.resolved_anchor_count} / ${evidence.total_anchor_count} resolved`
}

export function getEvidenceTone(
  theme: Theme,
  evidence?: CurationEvidenceSummary | null
): string {
  const isDark = theme.palette.mode === 'dark'

  if (!evidence || evidence.total_anchor_count === 0) {
    return theme.palette.text.secondary
  }

  const resolvedRatio = evidence.resolved_anchor_count / evidence.total_anchor_count

  if (resolvedRatio >= 0.75) {
    return isDark ? theme.palette.success.light : theme.palette.success.dark
  }

  if (resolvedRatio > 0) {
    return isDark ? theme.palette.warning.light : theme.palette.warning.dark
  }

  return evidence.degraded
    ? (isDark ? theme.palette.error.light : theme.palette.error.dark)
    : theme.palette.text.secondary
}

export function getValidationSegmentStyles(
  theme: Theme,
  validation?: CurationValidationSummary | null
): Array<{ color: string; flex: number }> {
  const buckets = getValidationBuckets(validation)

  return [
    {
      color: buckets.success > 0
        ? theme.palette.success.main
        : alpha(theme.palette.text.secondary, 0.18),
      flex: buckets.success || 1,
    },
    {
      color: buckets.warning > 0
        ? theme.palette.warning.main
        : alpha(theme.palette.text.secondary, 0.18),
      flex: buckets.warning || 1,
    },
    {
      color: buckets.error > 0
        ? theme.palette.error.main
        : alpha(theme.palette.text.secondary, 0.18),
      flex: buckets.error || 1,
    },
    {
      color: buckets.neutral > 0
        ? theme.palette.grey[500]
        : alpha(theme.palette.text.secondary, 0.18),
      flex: buckets.neutral || 1,
    },
  ]
}
