import { sha256 } from '@noble/hashes/sha2.js'
import { canonicalAuthoringJson } from '../../authoringContext'
import { validateFlowDraft } from '@/services/agentStudioService'
import type { FlowDraftValidationResponse } from '@/services/agentStudioService'
import type { FlowDefinition } from '../types'

export type FlowFieldCatalogMap = NonNullable<FlowDraftValidationResponse['projection_fields_by_node']>
export type FlowNodeFieldCatalog = FlowFieldCatalogMap[string]
export type FlowFieldCatalogEntry = FlowNodeFieldCatalog['fields'][number]

export const VALUE_TYPE_LABELS: Record<string, string> = {
  string: 'Text',
  integer: 'Whole number',
  number: 'Decimal number',
  boolean: 'Yes or no',
  object: 'Answer with parts',
  list: 'List',
  array: 'List',
  enum: 'Choice',
  float: 'Decimal number',
  curie: 'Identifier',
  identifier: 'Identifier',
  object_ref: 'Reference to an item',
  field_ref: 'Reference to a detail',
}

export function fixedChoiceValues(
  field: Pick<FlowFieldCatalogEntry, 'schema_kind' | 'enum_values' | 'curation_choices'>,
): string[] {
  if (Array.isArray(field.curation_choices) && field.curation_choices.length > 0) {
    return field.curation_choices
  }
  if (Array.isArray(field.enum_values) && field.enum_values.length > 0) {
    return field.enum_values
  }
  if (field.schema_kind === 'boolean') {
    return ['Yes', 'No']
  }
  return []
}

export function isFixedChoiceCatalogField(
  field: Pick<FlowFieldCatalogEntry, 'schema_kind' | 'enum_values' | 'curation_choices'>,
): boolean {
  return (
    field.schema_kind === 'enum'
    || field.schema_kind === 'boolean'
    || (Array.isArray(field.curation_choices) && field.curation_choices.length > 0)
    || (Array.isArray(field.enum_values) && field.enum_values.length > 0)
  )
}

export function moveListItem<T>(items: T[], index: number, delta: number): T[] {
  const target = index + delta
  if (index < 0 || index >= items.length || target < 0 || target >= items.length) {
    return items
  }
  const next = [...items]
  ;[next[index], next[target]] = [next[target], next[index]]
  return next
}

export async function validateFlowDraftCandidate(
  definition: FlowDefinition,
): Promise<FlowDraftValidationResponse> {
  const digest = sha256(new TextEncoder().encode(canonicalAuthoringJson(definition)))
  const fingerprint = `sha256:${Array.from(digest, (byte) => byte.toString(16).padStart(2, '0')).join('')}`
  return validateFlowDraft(definition, 'pre_apply', fingerprint, fingerprint)
}

export async function loadFlowFieldCatalog(definition: FlowDefinition): Promise<FlowFieldCatalogMap> {
  const result = await validateFlowDraftCandidate(definition)
  return result.projection_fields_by_node || {}
}
