import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import type { ValidationCandidateMatch } from '@/features/curation/types'
import type { HorizontalGridFieldCell } from './horizontalGridModel'

export type CandidateDisposition = 'selected' | 'plausible' | 'unassessed' | 'excluded'

export interface NormalizedCandidateAssessment {
  disposition: CandidateDisposition
  dispositionLabel: string | null
  explanation: string | null
}

export interface NormalizedCandidateMatch {
  key: string
  label: string | null
  identifier: string | null
  disposition: CandidateDisposition
  dispositionLabel: string | null
  reason: string | null
  assessments: NormalizedCandidateAssessment[]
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

function candidateExplanation(match: ValidationCandidateMatch): string | null {
  return cleanText(match.scientific_assessment?.explanation)
}

function appendUniqueAssessment(
  assessments: NormalizedCandidateAssessment[],
  next: NormalizedCandidateAssessment,
): NormalizedCandidateAssessment[] {
  if (next.disposition === 'unassessed' && !next.explanation) {
    return assessments
  }
  const alreadyPresent = assessments.some(
    (item) => item.disposition === next.disposition && item.explanation === next.explanation,
  )
  return alreadyPresent ? assessments : [...assessments, next]
}

/**
 * Deduplicate mirrored candidate matches per identity while preserving distinct
 * scientific assessments (explanations and dispositions) attached to repeated
 * records, ordered with selected/plausible candidates first and excluded last.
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
    const explanation = candidateExplanation(raw)
    const key = identifier ? `id:${identifier}` : `label:${label}`
    const assessment: NormalizedCandidateAssessment = {
      disposition,
      dispositionLabel: DISPOSITION_LABELS[disposition],
      explanation,
    }

    const existing = deduped.get(key)
    if (!existing) {
      deduped.set(key, {
        order: index,
        item: {
          key,
          label,
          identifier,
          disposition,
          dispositionLabel: DISPOSITION_LABELS[disposition],
          reason: explanation,
          assessments: appendUniqueAssessment([], assessment),
        },
      })
      return
    }

    const assessments = appendUniqueAssessment(existing.item.assessments, assessment)
    const existingPriority = DISPOSITION_PRIORITY[existing.item.disposition]
    const nextPriority = DISPOSITION_PRIORITY[disposition]
    const bestDisposition = nextPriority < existingPriority ? disposition : existing.item.disposition
    const bestReason = nextPriority < existingPriority
      ? (explanation ?? existing.item.reason)
      : (existing.item.reason ?? explanation)

    deduped.set(key, {
      order: existing.order,
      item: {
        key,
        label: existing.item.label ?? label,
        identifier: existing.item.identifier ?? identifier,
        disposition: bestDisposition,
        dispositionLabel: DISPOSITION_LABELS[bestDisposition],
        reason: bestReason,
        assessments,
      },
    })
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
