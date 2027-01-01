import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import type { ValidationCandidateMatch } from '@/features/curation/types'
import type { HorizontalGridFieldCell } from './horizontalGridModel'

export type CandidateDisposition = 'selected' | 'plausible' | 'unassessed' | 'excluded'

export interface NormalizedCandidateMatch {
  key: string
  label: string | null
  identifier: string | null
  disposition: CandidateDisposition
  dispositionLabel: string | null
  reason: string | null
  score: number | null
  raw: ValidationCandidateMatch
}

const DISPOSITION_PRIORITY: Record<CandidateDisposition, number> = {
  selected: 0,
  plausible: 1,
  unassessed: 2,
  excluded: 3,
}

const DISPOSITION_LABELS: Record<CandidateDisposition, string | null> = {
  selected: 'Selected',
  plausible: 'Plausible',
  unassessed: null,
  excluded: 'Excluded',
}

function cleanText(value: unknown): string | null {
  if (typeof value !== 'string') {
    return null
  }
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}

function normalizeDisposition(match: ValidationCandidateMatch): CandidateDisposition {
  const raw = cleanText(match.scientific_assessment?.disposition)?.toLowerCase()
  if (raw === 'selected' || raw === 'plausible' || raw === 'excluded') {
    return raw
  }
  return 'unassessed'
}

function candidateReason(match: ValidationCandidateMatch): string | null {
  const assessment = match.scientific_assessment
  if (!assessment) {
    return null
  }
  return cleanText(assessment.explanation) ?? cleanText(assessment.reason)
}

/**
 * Deduplicate and order validator candidate matches with plausible/selected
 * candidates first and excluded candidates last, preserving validator rank
 * order within each disposition bucket.
 */
export function normalizeCandidateMatches(
  matches: readonly ValidationCandidateMatch[] | null | undefined,
): NormalizedCandidateMatch[] {
  if (!matches || matches.length === 0) {
    return []
  }

  const deduped = new Map<string, { item: NormalizedCandidateMatch; order: number }>()

  matches.forEach((raw, index) => {
    const label = cleanText(raw.label)
    const identifier = cleanText(raw.identifier)
    if (!label && !identifier) {
      return
    }
    const disposition = normalizeDisposition(raw)
    const reason = candidateReason(raw)
    const score = typeof raw.score === 'number' && Number.isFinite(raw.score) ? raw.score : null
    const key = identifier ? `id:${identifier}` : `label:${label}`
    const candidate: NormalizedCandidateMatch = {
      key,
      label,
      identifier,
      disposition,
      dispositionLabel: DISPOSITION_LABELS[disposition],
      reason,
      score,
      raw,
    }

    const existing = deduped.get(key)
    if (!existing) {
      deduped.set(key, { item: candidate, order: index })
      return
    }

    const existingPriority = DISPOSITION_PRIORITY[existing.item.disposition]
    const nextPriority = DISPOSITION_PRIORITY[disposition]
    if (nextPriority < existingPriority) {
      deduped.set(key, {
        order: existing.order,
        item: {
          ...candidate,
          label: candidate.label ?? existing.item.label,
          identifier: candidate.identifier ?? existing.item.identifier,
          reason: candidate.reason ?? existing.item.reason,
          score: candidate.score ?? existing.item.score,
        },
      })
    } else if (!existing.item.label || !existing.item.reason || existing.item.score === null) {
      deduped.set(key, {
        order: existing.order,
        item: {
          ...existing.item,
          label: existing.item.label ?? candidate.label,
          reason: existing.item.reason ?? candidate.reason,
          score: existing.item.score ?? candidate.score,
        },
      })
    }
  })

  return [...deduped.values()]
    .sort((left, right) => {
      const priorityDiff =
        DISPOSITION_PRIORITY[left.item.disposition] - DISPOSITION_PRIORITY[right.item.disposition]
      return priorityDiff !== 0 ? priorityDiff : left.order - right.order
    })
    .map((entry) => entry.item)
}

export function formatCandidateMatchPlainText(candidate: NormalizedCandidateMatch): string {
  const cleanLabel = candidate.label ? stripScientificMarkup(candidate.label) : null
  if (cleanLabel && candidate.identifier && cleanLabel !== candidate.identifier) {
    return `${cleanLabel} (${candidate.identifier})`
  }
  return cleanLabel ?? candidate.identifier ?? ''
}

export function collectRowCandidateMatches(
  cells: readonly HorizontalGridFieldCell[],
): ValidationCandidateMatch[] {
  const collected: ValidationCandidateMatch[] = []
  for (const cell of cells) {
    if (!cell.hasField || cell.state === 'resolved') {
      continue
    }
    const matches = cell.fieldValidation?.candidate_matches
    if (matches && matches.length > 0) {
      collected.push(...matches)
    }
  }
  return collected
}
