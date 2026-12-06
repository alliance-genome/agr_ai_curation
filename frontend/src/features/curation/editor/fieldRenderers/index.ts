import type { CurationDraftField } from '@/features/curation/types'

export type RenderAs =
  | 'default'
  | 'json'
  | 'chip'
  | 'curie-chip'
  | 'sub-table'
  | 'evidence-locator'
  | 'term-chip'
  | 'divergence'
  | 'notes'

const KNOWN_RENDERERS = new Set<RenderAs>([
  'chip',
  'curie-chip',
  'sub-table',
  'evidence-locator',
  'term-chip',
  'divergence',
  'notes',
  'json',
  'default',
])

export function fieldHints(field: Pick<CurationDraftField, 'metadata'>): Record<string, unknown> {
  const metadata = field.metadata
  const nested = metadata.field_metadata
  return nested && typeof nested === 'object' && !Array.isArray(nested)
    ? nested as Record<string, unknown>
    : {}
}

export function resolveValueLabelsFromMetadata(
  metadata: Record<string, unknown> | null | undefined,
): Record<string, string> | null {
  if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) {
    return null
  }
  const nested = metadata.field_metadata
  const nestedDisplay =
    nested && typeof nested === 'object' && !Array.isArray(nested)
      ? (nested as Record<string, unknown>).display
      : undefined
  const rawDisplay = nestedDisplay ?? metadata.display
  if (!rawDisplay || typeof rawDisplay !== 'object' || Array.isArray(rawDisplay)) {
    return null
  }
  const rawLabels = (rawDisplay as Record<string, unknown>).value_labels
  if (!rawLabels || typeof rawLabels !== 'object' || Array.isArray(rawLabels)) {
    return null
  }
  const entries = Object.entries(rawLabels as Record<string, unknown>).filter(
    (entry): entry is [string, string] =>
      entry[0].trim().length > 0 && typeof entry[1] === 'string' && entry[1].trim().length > 0,
  )
  return entries.length > 0 ? Object.fromEntries(entries) : null
}

export function formatValueWithLabels(
  value: unknown,
  valueLabels: Record<string, string> | null | undefined,
): string | null {
  if (!valueLabels || value === null || value === undefined) {
    return null
  }
  if (typeof value === 'boolean' || typeof value === 'number') {
    const key = String(value)
    return Object.prototype.hasOwnProperty.call(valueLabels, key) ? valueLabels[key] : null
  }
  if (typeof value === 'string') {
    return Object.prototype.hasOwnProperty.call(valueLabels, value) ? valueLabels[value] : null
  }
  return null
}

export function resolveRenderAs(field: Pick<CurationDraftField, 'metadata' | 'field_type'>): RenderAs {
  const hint = fieldHints(field).render_as

  if (typeof hint === 'string' && KNOWN_RENDERERS.has(hint as RenderAs)) {
    return hint as RenderAs
  }

  if (
    field.field_type === 'array' ||
    field.field_type === 'object' ||
    field.field_type === 'json'
  ) {
    return 'json'
  }

  return 'default'
}

export { default as ChipFieldValue } from './ChipFieldValue'
export { default as CurieChipFieldValue } from './CurieChipFieldValue'
export { default as DivergenceFieldValue } from './DivergenceFieldValue'
export { default as EvidenceLocatorFieldValue } from './EvidenceLocatorFieldValue'
export { default as SubTableFieldValue } from './SubTableFieldValue'
