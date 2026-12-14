import type { CurationAdapterEditorPack } from './types'

import { referenceEditorPack } from './reference'

const CURATION_ADAPTER_EDITOR_PACKS = new Map<string, CurationAdapterEditorPack>([
  [referenceEditorPack.adapterKey, referenceEditorPack],
])

// CV option presentation and dynamic scope subtitles are intentionally not
// dispatched by adapter_key here: each registered backend CV provider declares
// its own optional `option_presentation` and `scope_label` on
// `CurationCVOptionsResponse`, rendered generically via `createCvOptionPresenter`
// so packages sharing an adapter name stay isolated.

export function getCurationAdapterEditorPack(
  adapterKey?: string | null,
): CurationAdapterEditorPack | null {
  if (!adapterKey) {
    return null
  }

  return CURATION_ADAPTER_EDITOR_PACKS.get(adapterKey) ?? null
}

export { REFERENCE_ADAPTER_KEY } from './reference'
export {
  createCvOptionPresenter,
  deriveCvOptionSubtitle,
  presentCvOptionWithDescriptor,
} from './cvOptionPresentation'
export type {
  CurationAdapterEditorPack,
  CurationAdapterFieldLayoutEntry,
} from './types'
