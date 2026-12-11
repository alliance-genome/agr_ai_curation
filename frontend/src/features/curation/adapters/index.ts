import type { CurationCandidate } from '@/features/curation/types'
import type { CurationAdapterEditorPack } from './types'

import {
  CATALOGUE_CV_OPTION_PRESENTER,
  type CvOptionPresenter,
} from './cvOptionPresentation'
import {
  DISEASE_ADAPTER_KEY,
  resolveDiseaseCvPickerScope,
  type CvPickerScopeDescriptor,
  type CvPickerScopeResolver,
} from './disease/cvPickerScope'
import { referenceEditorPack } from './reference'

const CURATION_ADAPTER_EDITOR_PACKS = new Map<string, CurationAdapterEditorPack>([
  [referenceEditorPack.adapterKey, referenceEditorPack],
])

const CV_PICKER_SCOPE_RESOLVERS = new Map<string, CvPickerScopeResolver>([
  [DISEASE_ADAPTER_KEY, resolveDiseaseCvPickerScope],
])

const CV_OPTION_PRESENTERS = new Map<string, CvOptionPresenter>([
  ['allele', CATALOGUE_CV_OPTION_PRESENTER],
  [DISEASE_ADAPTER_KEY, CATALOGUE_CV_OPTION_PRESENTER],
  ['gene', CATALOGUE_CV_OPTION_PRESENTER],
  ['gene_expression', CATALOGUE_CV_OPTION_PRESENTER],
  ['go', CATALOGUE_CV_OPTION_PRESENTER],
  ['phenotype', CATALOGUE_CV_OPTION_PRESENTER],
  ['topic_entity_tag', CATALOGUE_CV_OPTION_PRESENTER],
])

export function getCurationAdapterEditorPack(
  adapterKey?: string | null,
): CurationAdapterEditorPack | null {
  if (!adapterKey) {
    return null
  }

  return CURATION_ADAPTER_EDITOR_PACKS.get(adapterKey) ?? null
}

export function resolveCurationCvPickerScope(
  candidate: CurationCandidate | null | undefined,
  pickerPath: string,
): CvPickerScopeDescriptor | null {
  if (!candidate?.adapter_key) {
    return null
  }
  const resolver = CV_PICKER_SCOPE_RESOLVERS.get(candidate.adapter_key)
  return resolver ? resolver(candidate, pickerPath) : null
}

export function getCurationCvOptionPresenter(
  adapterKey?: string | null,
): CvOptionPresenter | null {
  if (!adapterKey) {
    return null
  }
  return CV_OPTION_PRESENTERS.get(adapterKey) ?? null
}

export { DISEASE_ADAPTER_KEY } from './disease/cvPickerScope'
export { REFERENCE_ADAPTER_KEY } from './reference'
export {
  CATALOGUE_CV_OPTION_PRESENTER,
  deriveCatalogueVocabularySubtitle,
  presentCatalogueCvOption,
} from './cvOptionPresentation'
export type { CvOptionPresenter } from './cvOptionPresentation'
export type {
  CurationAdapterEditorPack,
  CurationAdapterFieldLayoutEntry,
} from './types'
export type {
  CvPickerScopeDescriptor,
  CvPickerScopeResolver,
} from './disease/cvPickerScope'

