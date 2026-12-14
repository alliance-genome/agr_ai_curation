import type {
  CurationCVOption,
  CurationCVOptionPresentation,
} from '@/features/curation/types'
import type { PickerOptionItem } from '@/features/curation/grid/StaticOptionPickerDialog'

interface CvOptionPresenter {
  presentOption: (option: CurationCVOption) => PickerOptionItem
  deriveVocabularySubtitle?: (options: readonly CurationCVOption[]) => string | null
}

const FORBIDDEN_CV_PRESENTATION_DETAIL_KEYS = new Set(['candidate_key', 'internal_id'])

function trimmedString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null
}

function allowedDetailKey(key?: string | null): string | null {
  const normalized = trimmedString(key)
  if (!normalized || FORBIDDEN_CV_PRESENTATION_DETAIL_KEYS.has(normalized)) {
    return null
  }
  return normalized
}

function readOwnDetail(details: Record<string, unknown>, key?: string | null): unknown {
  const safeKey = allowedDetailKey(key)
  if (!safeKey || !Object.prototype.hasOwnProperty.call(details, safeKey)) {
    return undefined
  }
  return details[safeKey]
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return []
  }
  return value
    .map((item) => trimmedString(item))
    .filter((item): item is string => Boolean(item))
}

/**
 * Format controlled-vocabulary options using a generic presentation descriptor
 * declared by the registered backend CV provider.
 * Never surfaces or indexes opaque `candidate_key` or `internal_id` values.
 */
export function presentCvOptionWithDescriptor(
  option: CurationCVOption,
  presentation: CurationCVOptionPresentation,
): PickerOptionItem {
  const details = option.details ?? {}
  const primaryLabel = trimmedString(readOwnDetail(details, presentation.primary_label_field))
  const identifierValue = trimmedString(readOwnDetail(details, presentation.identifier_field))
  const explicitDescription = trimmedString(readOwnDetail(details, presentation.description_field))
  const descriptionList = stringList(readOwnDetail(details, presentation.description_list_field))

  const trimmedOptionLabel = trimmedString(option.label)
  const comparableOptionLabel = trimmedOptionLabel ?? option.label
  const usePrimaryField = Boolean(primaryLabel && primaryLabel !== comparableOptionLabel)
  const label = usePrimaryField ? primaryLabel! : option.label
  const comparableLabel = usePrimaryField ? primaryLabel! : comparableOptionLabel
  const identifierText = identifierValue && identifierValue !== comparableLabel
    ? identifierValue
    : usePrimaryField
      ? trimmedOptionLabel
      : null

  let description: string | null = explicitDescription
  if (!description && descriptionList.length > 0) {
    description = descriptionList.length <= 2
      ? descriptionList.join(', ')
      : `${descriptionList.slice(0, 2).join(', ')} +${descriptionList.length - 2}`
  }

  // Preserve ordered search values (including repeated abbreviations) so multi-word
  // substring queries like "<abbr> <species>" continue matching consistently.
  const searchParts: string[] = []
  const appendSearchPart = (part: string | null) => {
    if (part) {
      searchParts.push(part)
    }
  }

  appendSearchPart(trimmedOptionLabel ?? (option.label || null))
  for (const fieldKey of presentation.search_fields ?? []) {
    const rawValue = readOwnDetail(details, fieldKey)
    if (typeof rawValue === 'string') {
      appendSearchPart(trimmedString(rawValue))
    } else if (Array.isArray(rawValue)) {
      for (const item of stringList(rawValue)) {
        appendSearchPart(item)
      }
    }
  }

  return {
    value: option.candidate_key,
    label,
    identifierText,
    description,
    searchText: searchParts.join(' '),
  }
}

export function deriveCvOptionSubtitle(
  options: readonly CurationCVOption[],
  presentation: CurationCVOptionPresentation,
): string | null {
  const subtitleKey = allowedDetailKey(presentation.subtitle_field)
  if (!subtitleKey) {
    return null
  }
  const values = new Set<string>()
  for (const option of options) {
    const value = trimmedString(readOwnDetail(option.details ?? {}, subtitleKey))
    if (value) {
      values.add(value)
    }
  }
  if (values.size !== 1) {
    return null
  }
  const [subtitleValue] = [...values]
  const prefix = trimmedString(presentation.subtitle_prefix)
  return prefix ? `${prefix} · ${subtitleValue}` : subtitleValue
}

export function createCvOptionPresenter(
  presentation?: CurationCVOptionPresentation | null,
): CvOptionPresenter | null {
  if (!presentation) {
    return null
  }
  return {
    presentOption: (option) => presentCvOptionWithDescriptor(option, presentation),
    deriveVocabularySubtitle: (options) => deriveCvOptionSubtitle(options, presentation),
  }
}
