import type { CurationCVOption } from '@/features/curation/types'
import type { PickerOptionItem } from '@/features/curation/grid/StaticOptionPickerDialog'

export interface CvOptionPresenter {
  presentOption: (option: CurationCVOption) => PickerOptionItem
  deriveVocabularySubtitle?: (options: readonly CurationCVOption[]) => string | null
}

function trimmedString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return []
  }
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
}

/**
 * Format controlled-vocabulary and data-provider options returned by the
 * bundled domain catalogue providers (vocabulary_terms / data_providers).
 * Never surfaces or indexes opaque `candidate_key` or `internal_id` values.
 */
export function presentCatalogueCvOption(option: CurationCVOption): PickerOptionItem {
  const details = option.details ?? {}
  const displayName = trimmedString(details.display_name)
  const abbreviation = trimmedString(details.abbreviation)
  const termName = trimmedString(details.term_name)
  const species = stringList(details.species)
  const explicitDescription = trimmedString(details.description)

  const useDisplayNameAsPrimary = Boolean(displayName && displayName !== option.label)
  const label = useDisplayNameAsPrimary ? displayName! : option.label
  const identifierText = useDisplayNameAsPrimary
    ? option.label
    : abbreviation && abbreviation !== label
      ? abbreviation
      : null

  let description: string | null = explicitDescription
  if (!description && species.length > 0) {
    description = species.length <= 2
      ? species.join(', ')
      : `${species.slice(0, 2).join(', ')} +${species.length - 2}`
  }

  const searchParts = [
    option.label,
    displayName,
    abbreviation,
    termName,
    ...species,
  ].filter((part): part is string => Boolean(part))

  return {
    value: option.candidate_key,
    label,
    identifierText,
    description,
    searchText: searchParts.join(' '),
  }
}

export function deriveCatalogueVocabularySubtitle(
  options: readonly CurationCVOption[],
): string | null {
  const vocabularies = new Set<string>()
  for (const option of options) {
    const vocab = trimmedString(option.details?.vocabulary)
    if (vocab) {
      vocabularies.add(vocab)
    }
  }
  if (vocabularies.size !== 1) {
    return null
  }
  const [vocabulary] = [...vocabularies]
  return `Allowed values · ${vocabulary}`
}

export const CATALOGUE_CV_OPTION_PRESENTER: CvOptionPresenter = {
  presentOption: presentCatalogueCvOption,
  deriveVocabularySubtitle: deriveCatalogueVocabularySubtitle,
}
