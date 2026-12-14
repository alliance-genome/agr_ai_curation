import type { CurationCandidate } from '@/features/curation/types'
import type { CurationAdapterEditorPack } from './types'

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

// CV option presentation is intentionally not dispatched by adapter_key here:
// each registered backend CV provider declares its own optional generic
// `option_presentation` descriptor on `CurationCVOptionsResponse`, rendered via
// `createCvOptionPresenter` so packages sharing an adapter name stay isolated.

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

export { DISEASE_ADAPTER_KEY } from './disease/cvPickerScope'
export { REFERENCE_ADAPTER_KEY } from './reference'
export {
  createCvOptionPresenter,
  deriveCvOptionSubtitle,
  presentCvOptionWithDescriptor,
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
