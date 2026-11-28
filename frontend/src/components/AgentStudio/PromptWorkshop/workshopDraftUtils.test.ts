import { describe, expect, it } from 'vitest'

import type { ToolIdeaRequest } from '@/types/promptExplorer'
import { emptyOutputDraft } from './workshopOutputDraft'
import {
  buildDiscussDraftMessage,
  buildDiscussPromptMessage,
  changedOverrideGroups,
  computeDirtyState,
  describeChangedSections,
  formatCharCount,
  formatRelativeTime,
  resolveModelSelection,
  resolveReasoningSelection,
  shortRequestId,
  toolIdeaStatusLabel,
  type DraftFields,
} from './workshopDraftUtils'

function buildFields(overrides: Partial<DraftFields> = {}): DraftFields {
  return {
    name: 'Agent',
    description: '',
    customPrompt: 'Prompt',
    groupPromptOverrides: {},
    includeGroupRules: true,
    visibility: 'private',
    allowedGroupIds: [],
    modelId: 'model-a',
    modelReasoning: 'medium',
    toolIds: ['search_document'],
    outputDraft: emptyOutputDraft(),
    icon: 'x',
    ...overrides,
  }
}

function buildRequest(overrides: Partial<ToolIdeaRequest> = {}): ToolIdeaRequest {
  return {
    id: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
    user_id: 1,
    title: 'Need a tool',
    description: 'desc',
    opus_conversation: [],
    status: 'submitted',
    created_at: '2026-08-28T10:00:00Z',
    updated_at: '2026-08-28T10:00:00Z',
    ...overrides,
  }
}

describe('computeDirtyState', () => {
  it('reports clean when the draft matches the snapshot', () => {
    const fields = buildFields()
    const dirty = computeDirtyState(fields, { ...fields, toolIds: [...fields.toolIds] })
    expect(dirty).toEqual({ setup: false, prompt: false, tools: false, outputStructure: false, groups: [], any: false })
  })

  it('reports clean when there is no snapshot yet', () => {
    expect(computeDirtyState(buildFields(), null).any).toBe(false)
  })

  it('attributes identity, model, and sharing edits to Setup', () => {
    const saved = buildFields()
    expect(computeDirtyState(buildFields({ name: 'Renamed' }), saved).setup).toBe(true)
    expect(computeDirtyState(buildFields({ modelReasoning: 'high' }), saved).setup).toBe(true)
    expect(computeDirtyState(buildFields({ visibility: 'project' }), saved).setup).toBe(true)
    expect(computeDirtyState(buildFields({ allowedGroupIds: ['GROUP_A'] }), saved).setup).toBe(true)
    expect(computeDirtyState(buildFields({ name: 'Renamed' }), saved).prompt).toBe(false)
  })

  it('attributes prompt text and the runtime toggle to Prompt', () => {
    const saved = buildFields()
    const dirty = computeDirtyState(buildFields({ customPrompt: 'Changed', includeGroupRules: false }), saved)
    expect(dirty.prompt).toBe(true)
    expect(dirty.setup).toBe(false)
    expect(dirty.any).toBe(true)
  })

  it('lists each group whose override changed', () => {
    const saved = buildFields({ groupPromptOverrides: { GROUP_A: 'old', GROUP_B: 'same' } })
    const dirty = computeDirtyState(
      buildFields({ groupPromptOverrides: { GROUP_A: 'new', GROUP_B: 'same', GROUP_D: 'added' } }),
      saved
    )
    expect(dirty.groups).toEqual(['GROUP_A', 'GROUP_D'])
    expect(dirty.prompt).toBe(false)
  })

  it('ignores tool order but not tool membership', () => {
    const saved = buildFields({ toolIds: ['a', 'b'] })
    expect(computeDirtyState(buildFields({ toolIds: ['b', 'a'] }), saved).tools).toBe(false)
    expect(computeDirtyState(buildFields({ toolIds: ['a'] }), saved).tools).toBe(true)
  })
})

describe('describeChangedSections', () => {
  it('produces the Save dialog line in section order', () => {
    const saved = buildFields({ groupPromptOverrides: {} })
    const dirty = computeDirtyState(
      buildFields({ name: 'X', customPrompt: 'Y', groupPromptOverrides: { GROUP_A: 'z' }, toolIds: [] }),
      saved
    )
    expect(describeChangedSections(dirty)).toEqual(['Setup', 'Your prompt', 'GROUP_A instructions', 'Tools'])
  })

  it('returns an empty list for a clean draft', () => {
    const fields = buildFields()
    expect(describeChangedSections(computeDirtyState(fields, fields))).toEqual([])
  })
})

describe('changedOverrideGroups', () => {
  it('detects removed overrides', () => {
    expect(changedOverrideGroups({}, { GROUP_C: 'text' })).toEqual(['GROUP_C'])
  })
})

describe('formatting helpers', () => {
  it('formats character counts compactly', () => {
    expect(formatCharCount('')).toBe('0')
    expect(formatCharCount('a'.repeat(999))).toBe('999')
    expect(formatCharCount('a'.repeat(1800))).toBe('1.8k')
    expect(formatCharCount('a'.repeat(12400))).toBe('12k')
  })

  it('formats relative save times', () => {
    const now = 1_000_000_000
    expect(formatRelativeTime(now - 10_000, now)).toBe('just now')
    expect(formatRelativeTime(now - 120_000, now)).toBe('2 min ago')
    expect(formatRelativeTime(now - 3 * 3_600_000, now)).toBe('3 h ago')
    expect(formatRelativeTime(now - 2 * 86_400_000, now)).toBe('2 d ago')
  })

  it('shortens request ids for display', () => {
    expect(shortRequestId('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')).toBe('aaaaaa')
  })

  it('maps tool request statuses to curator labels', () => {
    expect(toolIdeaStatusLabel(buildRequest({ status: 'submitted' }))).toBe('New')
    expect(toolIdeaStatusLabel(buildRequest({ status: 'in_progress' }))).toBe('In progress')
    expect(toolIdeaStatusLabel(buildRequest({ status: 'completed' }))).toBe('Shipped')
    expect(
      toolIdeaStatusLabel(buildRequest({ status: 'completed', resulting_tool_key: 'go_lookup' }))
    ).toBe('Shipped go_lookup')
    expect(toolIdeaStatusLabel(buildRequest({ status: 'declined' }))).toBe('Declined')
  })
})

describe('resolveReasoningSelection', () => {
  const models = [
    {
      model_id: 'm',
      name: 'M',
      provider: 'p',
      description: '',
      guidance: '',
      default: true,
      supports_reasoning: true,
      supports_temperature: false,
      reasoning_options: ['low', 'medium', 'high'],
      default_reasoning: 'medium',
      reasoning_descriptions: {},
      recommended_for: [],
      avoid_for: [],
      replaces: [],
    },
  ]

  it('keeps a valid candidate, falls back to the model default, then the first option', () => {
    expect(resolveReasoningSelection(models, 'm', 'HIGH')).toBe('high')
    expect(resolveReasoningSelection(models, 'm', 'bogus')).toBe('medium')
    expect(resolveReasoningSelection([{ ...models[0], default_reasoning: undefined }], 'm')).toBe('low')
    expect(resolveReasoningSelection(models, 'missing')).toBe('')
  })
})

describe('resolveModelSelection', () => {
  const option = (model_id: string, replaces: string[], isDefault = false) => ({
    model_id,
    name: model_id,
    provider: 'openai',
    description: '',
    guidance: '',
    default: isDefault,
    supports_reasoning: true,
    supports_temperature: false,
    reasoning_options: ['low', 'medium', 'high'],
    default_reasoning: 'medium',
    reasoning_descriptions: {},
    recommended_for: [],
    avoid_for: [],
    replaces,
  })
  const models = [option('sol-2', ['sol-1'], true), option('astra-2', ['astra-1'])]

  it('shows an agent saved on a replaced version as the option that replaces it', () => {
    expect(resolveModelSelection(models, 'sol-2', 'sol-1')).toBe('sol-2')
    // Stays in its own family; never switched to the default model.
    expect(resolveModelSelection(models, 'sol-2', 'astra-1')).toBe('astra-2')
  })

  it('keeps an offered id and uses the default for an unknown one', () => {
    expect(resolveModelSelection(models, 'sol-2', 'astra-2')).toBe('astra-2')
    expect(resolveModelSelection(models, 'sol-2', 'unknown-model')).toBe('sol-2')
  })
})

describe('AI Chat discussion quick-prompt builders', () => {
  it('uses the numbered-sentence evidence workflow in buildDiscussDraftMessage', () => {
    const message = buildDiscussDraftMessage('Paper Draft', 'ca_123', 'GROUP_A')
    expect(message).toContain('Discuss my Agent Workshop draft for "Paper Draft".')
    expect(message).toContain('search_document')
    expect(message).toContain('read_section/read_subsection/read_chunk numbered sentences (span_index)')
    expect(message).toContain('record_evidence(selections=[{chunk_index, span_index}, ...])')
    expect(message).not.toContain('read_chunk span IDs')
    expect(message).not.toContain('record_evidence(span_ids)')
    expect(message).toContain('Agent ID: ca_123')
    expect(message).toContain('Selected Group: GROUP_A')
  })

  it('uses the numbered-sentence evidence workflow in buildDiscussPromptMessage', () => {
    const message = buildDiscussPromptMessage('Paper Draft', 'unsaved_draft', '')
    expect(message).toContain('Help me improve the SYSTEM PROMPT for "Paper Draft".')
    expect(message).toContain('search_document for candidates')
    expect(message).toContain('read_section/read_subsection/read_chunk for numbered sentences (span_index)')
    expect(message).toContain('record_evidence(selections=[{chunk_index, span_index}, ...]) for retained evidence.')
    expect(message).not.toContain('read_chunk for span IDs')
    expect(message).not.toContain('record_evidence(span_ids)')
    expect(message).toContain('Agent ID: unsaved_draft')
    expect(message).toContain('Selected Group: none')
  })
})
