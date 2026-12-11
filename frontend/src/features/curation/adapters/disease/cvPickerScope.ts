import type { CurationCandidate } from '@/features/curation/types'
import { resolveEnvelopeFieldPath } from '@/features/curation/workspace/workspaceState'

export interface CvPickerScopeDescriptor {
  /** Stable key representing the active scope; changes trigger a fresh CV option lookup. */
  key: string
  /** Concise plain-English scope line shown above the allowed-values radio list. */
  label: string
}

export type CvPickerScopeResolver = (
  candidate: CurationCandidate,
  pickerPath: string,
) => CvPickerScopeDescriptor | null

export const DISEASE_ADAPTER_KEY = 'disease'

export const resolveDiseaseCvPickerScope: CvPickerScopeResolver = (candidate, pickerPath) => {
  if (pickerPath !== 'disease_relation') {
    return null
  }
  const subjectTypeField = candidate.draft.fields.find(
    (field) => resolveEnvelopeFieldPath(field) === 'disease_annotation_subject.subject_type',
  )
  const rawSubjectType = typeof subjectTypeField?.value === 'string'
    ? subjectTypeField.value.trim()
    : ''
  if (!rawSubjectType) {
    return null
  }
  const normalized = rawSubjectType.toLowerCase()
  const subjectLabel = normalized === 'agm' ? 'AGM' : normalized
  return {
    key: `disease_relation:${normalized}`,
    label: `Allowed relations for ${subjectLabel} rows`,
  }
}
