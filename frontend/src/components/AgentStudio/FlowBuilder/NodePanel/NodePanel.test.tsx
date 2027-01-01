import { createRef } from 'react'
import { render, screen, waitFor, within } from '@/test/test-utils'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  buildDomainEnvelopeMetadata,
  buildValidationAttachmentSelection,
} from '@/test/fixtures/agentStudioDomainEnvelope'
import type { AgentNode } from '../types'
import NodePanel from './NodePanel'
import type { NodePanelLeaveGuard } from './NodePanel'

const revisionMocks = vi.hoisted(() => ({ list: vi.fn(), select: vi.fn() }))
vi.mock('@/services/agentStudioService', () => ({
  listAgentExecutionRevisions: revisionMocks.list,
  selectFlowRevision: revisionMocks.select,
}))

const metadataMocks = vi.hoisted(() => ({
  agents: {} as Record<string, unknown>,
}))

vi.mock('@/contexts/AgentMetadataContext', () => ({
  useAgentMetadata: () => ({
    agents: metadataMocks.agents,
    refresh: vi.fn(),
    isLoading: false,
    error: null,
  }),
}))

vi.mock('@/hooks/useAgentIcon', () => ({
  useAgentIcon: () => 'AI',
}))

const optionalCheck = buildValidationAttachmentSelection({
  attachment_id: 'symbol',
  validator_binding_id: 'symbol_binding',
  curator_label: 'Confirm the gene symbol in the reference records',
  when_off: 'The gene symbol stays as the extractor wrote it.',
  allow_opt_out: true,
  blocking: false,
})

function buildNode(overrides: Partial<AgentNode['data']> = {}, type: AgentNode['type'] = 'agent'): AgentNode {
  return {
    id: 'node_1',
    type,
    position: { x: 0, y: 0 },
    data: {
      agent_id: 'gene_extractor',
      agent_display_name: 'Gene Extractor',
      output_key: 'gene_output',
      prompt_version: 1,
      validation_attachments: [optionalCheck],
      ...overrides,
    },
  }
}

const extractionMetadata = {
  gene_extractor: {
    name: 'Gene Extractor',
    icon: 'G',
    category: 'PDF Extraction',
    subcategory: 'PDF Extraction',
    domain_envelope: buildDomainEnvelopeMetadata(),
  },
  tsv_formatter: { name: 'TSV File Formatter', icon: 'T', category: 'Output', subcategory: 'Output' },
  custom_validator: { name: 'Custom validator', icon: 'V', category: 'Validation', subcategory: 'Data Validation' },
}

type PanelProps = Partial<React.ComponentProps<typeof NodePanel>>

function renderPanel(node: AgentNode, props: PanelProps = {}) {
  const onApply = vi.fn()
  const onDelete = vi.fn()
  const onHide = vi.fn()
  const onOpenAgent = vi.fn()
  const onTaskInstructionsAuthored = vi.fn()
  render(
    <NodePanel
      node={node}
      stepNumber={2}
      stepCount={4}
      stepNumbersById={{ node_0: 1, node_1: 2 }}
      mode="docked"
      onApply={onApply}
      onDelete={onDelete}
      onHide={onHide}
      onOpenAgent={onOpenAgent}
      onTaskInstructionsAuthored={onTaskInstructionsAuthored}
      {...props}
    />
  )
  return { onApply, onDelete, onHide, onOpenAgent, onTaskInstructionsAuthored }
}

describe('NodePanel', () => {
  beforeEach(() => {
    metadataMocks.agents = extractionMetadata
    revisionMocks.list.mockReset()
    revisionMocks.select.mockReset()
  })

  it('keeps revision selection local until Apply and restores the exact receipt on Cancel', async () => {
    const user = userEvent.setup()
    const oldReceipt = {
      agent_id: 'agent-uuid', agent_key: 'ca_agent-uuid', agent_revision_id: 'revision-old',
      revision: 1, fingerprint: 'old-fingerprint',
      output_contract: { output_state: 'none' as const },
    }
    const nextContract = {
      output_state: 'structured_extraction', output_mode: 'unprofiled_generic',
    }
    revisionMocks.list.mockResolvedValue({
      revisions: [{ id: 'revision-new', agent_id: 'agent-uuid', revision: 2,
        fingerprint: 'new-fingerprint', snapshot: { output_contract: nextContract } }],
      next_before_revision: null,
    })
    const newCheck = { ...optionalCheck, attachment_id: 'new-profile-check', enabled: false }
    revisionMocks.select.mockResolvedValue({
      agent_id: oldReceipt.agent_key, agent_revision_id: 'revision-new',
      execution_receipt: { ...oldReceipt, agent_revision_id: 'revision-new', revision: 2,
        fingerprint: 'new-fingerprint', output_contract: nextContract },
      validation_attachments: [newCheck],
    })
    const guard = createRef<NodePanelLeaveGuard>()
    const { onApply } = renderPanel(buildNode({
      agent_id: oldReceipt.agent_key, agent_revision_id: oldReceipt.agent_revision_id,
      execution_receipt: oldReceipt,
    }), { leaveGuardRef: guard })
    expect(revisionMocks.list).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Choose a saved revision' }))
    expect(revisionMocks.list).toHaveBeenCalledWith('agent-uuid', undefined)
    await user.click(await screen.findByRole('radio', { name: 'Revision 2' }))
    expect(onApply).not.toHaveBeenCalled()
    expect(guard.current?.captureAuthoringDraft().data).toMatchObject({
      agent_revision_id: 'revision-new', execution_receipt: { output_contract: nextContract },
      validation_attachments: [expect.objectContaining({ attachment_id: 'new-profile-check', enabled: false })],
    })
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(guard.current?.captureAuthoringDraft().data.execution_receipt).toEqual(oldReceipt)
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    await user.click(screen.getByRole('radio', { name: 'Revision 2' }))
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(onApply).toHaveBeenCalledWith('node_1', expect.objectContaining({
      agent_revision_id: 'revision-new', execution_receipt: {
        agent_id: 'agent-uuid', agent_key: 'ca_agent-uuid', agent_revision_id: 'revision-new',
        revision: 2, fingerprint: 'new-fingerprint', output_contract: nextContract,
      },
    }))
  })

  it('keeps the old revision after a failed refresh and ignores a pending refresh after Cancel', async () => {
    const user = userEvent.setup()
    const guard = createRef<NodePanelLeaveGuard>()
    const node = buildNode({ agent_id: 'ca_agent-uuid', agent_revision_id: 'old' })
    revisionMocks.list.mockResolvedValue({ revisions: [{ id: 'new', agent_id: 'agent-uuid', revision: 2,
      fingerprint: 'new-fingerprint', snapshot: { output_contract: { output_state: 'none' } } }], next_before_revision: null })
    revisionMocks.select.mockRejectedValueOnce(new Error('Review the attached validator before changing revisions.'))
    renderPanel(node, { leaveGuardRef: guard })
    await user.click(screen.getByRole('button', { name: 'Choose a saved revision' }))
    await user.click(await screen.findByRole('radio', { name: 'Revision 2' }))
    expect(await screen.findByText('Review the attached validator before changing revisions.')).toBeInTheDocument()
    expect(guard.current?.captureAuthoringDraft().data.agent_revision_id).toBe('old')
    let resolve!: (value: unknown) => void
    revisionMocks.select.mockReturnValueOnce(new Promise((done) => { resolve = done }))
    await user.click(screen.getByRole('radio', { name: 'Revision 2' }))
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    resolve({ ...node.data, agent_revision_id: 'new', validation_attachments: [] })
    await waitFor(() => expect(screen.queryByText('Refreshing automatic checks…')).not.toBeInTheDocument())
    expect(guard.current?.captureAuthoringDraft().data.agent_revision_id).toBe('old')
    expect(guard.current?.captureAuthoringDraft().data.validation_attachments).toHaveLength(1)
  })

  it.each([
    ['with the flow definition', true],
    ['without a flow definition', false],
  ])('sends only persisted step fields when selecting a revision %s', async (_label, withDefinition) => {
    const user = userEvent.setup()
    const node = buildNode({
      agent_id: 'ca_agent-uuid', agent_revision_id: 'old',
      hasError: true, errorMessage: 'Step needs attention', isSelected: true,
      outputBinding: { status: 'bound', sources: [{ sourceNodeId: 'node_0', sourceLabel: 'Input' }] },
    })
    revisionMocks.list.mockResolvedValue({ revisions: [{ id: 'new', agent_id: 'agent-uuid', revision: 2,
      fingerprint: 'new-fingerprint', snapshot: { output_contract: { output_state: 'none' } } }], next_before_revision: null })
    revisionMocks.select.mockResolvedValue({ ...buildNode().data, agent_id: 'ca_agent-uuid', agent_revision_id: 'new' })
    const flowDefinition = {
      version: '1.1' as const, entry_node_id: 'node_0', edges: [],
      nodes: [
        { id: 'node_0', type: 'task_input' as const, position: { x: 0, y: 0 },
          data: { agent_id: 'task_input', agent_display_name: 'Initial Instructions', output_key: 'task_input' } },
        { id: 'node_1', type: 'agent' as const, position: { x: 0, y: 0 },
          data: { agent_id: 'ca_agent-uuid', agent_display_name: 'Gene Extractor', output_key: 'gene_output' } },
      ],
    }
    renderPanel(node, withDefinition ? { flowDefinition } : {})
    await user.click(screen.getByRole('button', { name: 'Choose a saved revision' }))
    await user.click(await screen.findByRole('radio', { name: 'Revision 2' }))
    await waitFor(() => expect(revisionMocks.select).toHaveBeenCalledTimes(1))
    const [definition, nodeId, revisionId] = revisionMocks.select.mock.calls[0]
    expect(nodeId).toBe('node_1')
    expect(revisionId).toBe('new')
    const selected = definition.nodes.find((item: { id: string }) => item.id === 'node_1')
    expect(selected.type).toBe('agent')
    expect(selected.data).toMatchObject({ agent_id: 'ca_agent-uuid', agent_display_name: 'Gene Extractor', output_key: 'gene_output' })
    for (const field of ['hasError', 'errorMessage', 'isSelected', 'outputBinding']) {
      expect(selected.data).not.toHaveProperty(field)
    }
    expect(definition.nodes).toHaveLength(withDefinition ? 2 : 1)
  })

  it('preserves the draft selection when history fails and supports retry and pagination', async () => {
    const user = userEvent.setup()
    revisionMocks.list.mockRejectedValueOnce(new Error('unavailable'))
      .mockResolvedValueOnce({ revisions: [], next_before_revision: 3 })
      .mockResolvedValueOnce({ revisions: [], next_before_revision: null })
    const guard = createRef<NodePanelLeaveGuard>()
    renderPanel(buildNode({ agent_id: 'ca_agent-uuid', agent_revision_id: 'saved-pin' }), { leaveGuardRef: guard })
    await user.click(screen.getByRole('button', { name: 'Choose a saved revision' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Your selection has not changed')
    expect(guard.current?.captureAuthoringDraft().data.agent_revision_id).toBe('saved-pin')
    await user.click(screen.getByRole('button', { name: 'Retry loading revisions' }))
    await user.click(await screen.findByRole('button', { name: 'Load older revisions' }))
    expect(revisionMocks.list).toHaveBeenLastCalledWith('agent-uuid', 3)
    expect(await screen.findByText('No accessible saved revisions were found.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  })

  it('shows the step header and applies a check opt-out without the deprecated export flag', async () => {
    const user = userEvent.setup()
    const { onApply } = renderPanel(buildNode())

    expect(screen.getByRole('heading', { name: 'Gene Extractor' })).toBeInTheDocument()
    expect(screen.getByTestId('node-panel-step-line')).toHaveTextContent('Step 2 of 4 · gene_extractor v1')
    expect(screen.getByRole('heading', { name: 'Gene Extractor' })).not.toHaveStyle({ whiteSpace: 'nowrap' })
    expect(screen.getByText('Extraction step')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    expect(screen.queryByText('Unsaved changes')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Adjust optional checks (1)' }))
    await user.click(screen.getByRole('switch'))

    // The status pill sits on the kind-label row, beside Cancel and Apply.
    const pill = screen.getByText('Unsaved changes')
    expect(pill.parentElement).toContainElement(screen.getByText('Extraction step'))
    expect(pill.parentElement).toContainElement(screen.getByRole('button', { name: 'Apply' }))
    expect(screen.getByText('1 check runs on what this step extracts, 1 turned off for this flow.')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Apply' }))

    expect(onApply).toHaveBeenCalledTimes(1)
    const [nodeId, payload] = onApply.mock.calls[0]
    expect(nodeId).toBe('node_1')
    expect(payload.output_key).toBe('gene_output')
    expect(payload.validation_attachments[0]).toEqual(expect.objectContaining({ attachment_id: 'symbol', enabled: false }))
    expect(payload.validation_attachments[0]).not.toHaveProperty('export_blocking')
  })

  it('reverts the draft on Cancel', async () => {
    const user = userEvent.setup()
    renderPanel(buildNode({ custom_instructions: 'Original' }))

    const field = screen.getByRole('textbox', { name: 'Instructions for this step' })
    await user.clear(field)
    await user.type(field, 'Changed')
    expect(screen.getByText('Unsaved changes')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(field).toHaveValue('Original')
    expect(screen.queryByText('Unsaved changes')).not.toBeInTheDocument()
  })

  it('clarifies extraction-step custom-instruction boundaries without changing generic agent steps', () => {
    renderPanel(buildNode())
    expect(
      screen.getByText(
        'Guides extraction and quoting for this step only. These instructions cannot grant external database lookups or override locked validator rules.',
      ),
    ).toBeInTheDocument()
  })

  it('keeps generic agent step instruction help text for non-extraction agent steps', () => {
    metadataMocks.agents = {
      ...extractionMetadata,
      helper_agent: { name: 'Helper Agent', icon: 'H', category: 'General', subcategory: 'General' },
    }
    renderPanel(
      buildNode({
        agent_id: 'helper_agent',
        agent_display_name: 'Helper Agent',
        validation_attachments: undefined,
      }),
    )
    expect(screen.getByText("Added to the agent's prompt for this flow only.")).toBeInTheDocument()
  })

  it('requires task instructions on the input node and reports authored instructions', async () => {
    const user = userEvent.setup()
    const node = buildNode({ agent_id: 'task_input', agent_display_name: 'Initial Instructions', output_key: 'task_input', task_instructions: '', validation_attachments: undefined }, 'task_input')
    const { onApply, onTaskInstructionsAuthored } = renderPanel(node, { stepNumber: 1 })

    expect(screen.getByTestId('node-panel-step-line')).toHaveTextContent('Step 1 of 4 · task input')
    expect(screen.getByText('Task input')).toBeInTheDocument()
    expect(screen.queryByText('About this agent')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()

    await user.type(screen.getByRole('textbox', { name: 'Task instructions' }), 'Extract every gene.')
    await user.click(screen.getByRole('button', { name: 'Apply' }))

    expect(onApply).toHaveBeenCalledWith('node_1', { task_instructions: 'Extract every gene.', output_key: 'task_input' })
    expect(onTaskInstructionsAuthored).toHaveBeenCalledTimes(1)
  })

  it('shows output options and file naming for a file formatter', async () => {
    const user = userEvent.setup()
    const node = buildNode({ agent_id: 'tsv_formatter', agent_display_name: 'TSV File Formatter', output_key: 'tsv_output', validation_attachments: undefined, include_evidence: true })
    const { onApply } = renderPanel(node, {
      outputBinding: { status: 'bound', sources: [{ sourceNodeId: 'node_0', sourceLabel: 'Gene Extractor' }] },
    })

    expect(screen.getByText('Output step')).toBeInTheDocument()
    expect(screen.getByText(/Formats the results of/)).toHaveTextContent('Formats the results of Gene Extractor (step 1).')
    expect(screen.getByRole('switch', { name: 'Include the supporting evidence in the output' })).toBeChecked()

    await user.click(screen.getByRole('radio', { name: 'Custom prefix' }))
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    await user.type(screen.getByRole('textbox', { name: /Custom prefix/ }), 'results')
    expect(screen.getByText(/results_<node>_<hash>_<trace-id>\.tsv/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(onApply.mock.calls[0][1]).toEqual(expect.objectContaining({
      output_filename_template: 'results',
      include_evidence: true,
    }))
  })

  it('edits output instructions and opens AI help without discarding the draft', async () => {
    const user = userEvent.setup()
    const onOutputHelp = vi.fn()
    const node = buildNode({ agent_id: 'tsv_formatter', agent_display_name: 'TSV File Formatter', custom_instructions: 'Keep one row per allele.', validation_attachments: undefined })
    const { onApply } = renderPanel(node, { onOutputHelp })
    const instructions = screen.getByRole('textbox', { name: 'Output instructions' })
    await user.clear(instructions)
    await user.type(instructions, 'Columns: allele name, identifier. Leave missing IDs blank.')
    await user.click(screen.getByRole('button', { name: 'Need help with your output? Chat with AI' }))
    expect(onOutputHelp).toHaveBeenCalledWith('tsv_formatter', 'TSV File Formatter', expect.stringContaining('internal step reference: node_1'))
    expect(instructions).toHaveValue('Columns: allele name, identifier. Leave missing IDs blank.')
    expect(onApply).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(onApply).toHaveBeenCalledWith('node_1', expect.objectContaining({ custom_instructions: 'Columns: allele name, identifier. Leave missing IDs blank.' }))
  })

  it('keeps output instructions but disables them in explicit direct mode', async () => {
    const user = userEvent.setup()
    const node = buildNode({ agent_id: 'tsv_formatter', agent_display_name: 'TSV', custom_instructions: 'Combine suppliers.', validation_attachments: undefined }, 'output')
    const { onApply } = renderPanel(node)
    await user.click(screen.getByRole('switch', { name: 'Export structured data directly — faster' }))
    const instructions = screen.getByRole('textbox', { name: 'Output instructions' })
    expect(instructions).toBeDisabled()
    expect(instructions).toHaveValue('Combine suppliers.')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(onApply).toHaveBeenCalledWith('node_1', expect.objectContaining({ export_execution_mode: 'direct', custom_instructions: 'Combine suppliers.' }))
  })

  it('names the extraction step a custom validator attaches to', () => {
    const node = buildNode({ agent_id: 'custom_validator', agent_display_name: 'Custom validator', validation_attachments: undefined })
    renderPanel(node, { validatorAttachment: { sourceLabel: 'Gene Extractor', sourceStep: 2, replacesLabel: 'Gene lookup' } })

    expect(screen.getByText('Validation step')).toBeInTheDocument()
    expect(screen.getByText(/Attaches to/)).toHaveTextContent('Attaches to Gene Extractor (step 2) and replaces its Gene lookup check for this flow.')
    expect(screen.getByRole('textbox', { name: 'Steering prompt' })).toBeInTheDocument()
  })

  it('links the About row to the Agent Browser tabs', async () => {
    const user = userEvent.setup()
    const { onOpenAgent } = renderPanel(buildNode())

    await user.click(screen.getByRole('button', { name: 'Envelope' }))
    expect(onOpenAgent).toHaveBeenCalledWith({ agentId: 'gene_extractor', tab: 'envelope' })
    await user.click(screen.getByRole('button', { name: 'Prompts' }))
    expect(onOpenAgent).toHaveBeenCalledWith({ agentId: 'gene_extractor', tab: 'prompts' })
  })

  it('offers Delete step in the overflow menu and Hide panel in the header', async () => {
    const user = userEvent.setup()
    const { onDelete, onHide } = renderPanel(buildNode())

    await user.click(screen.getByRole('button', { name: 'More step actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Delete step' }))
    expect(onDelete).toHaveBeenCalledWith('node_1')

    await user.click(screen.getByRole('button', { name: 'Hide panel' }))
    expect(onHide).toHaveBeenCalledTimes(1)
  })

  it('asks before hiding the panel while edits are unapplied', async () => {
    const user = userEvent.setup()
    const { onHide, onApply } = renderPanel(buildNode({ custom_instructions: '' }))

    await user.type(screen.getByRole('textbox', { name: 'Instructions for this step' }), 'Only the results section.')
    await user.click(screen.getByRole('button', { name: 'Hide panel' }))

    const dialog = await screen.findByRole('dialog', { name: 'Apply changes to step 2?' })
    await user.click(within(dialog).getByRole('button', { name: 'Keep editing' }))
    expect(onHide).not.toHaveBeenCalled()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await user.click(screen.getByRole('button', { name: 'Hide panel' }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Apply' }))
    expect(onApply).toHaveBeenCalledTimes(1)
    expect(onHide).toHaveBeenCalledTimes(1)
  })

  it('pins a configuration error under the header', () => {
    renderPanel(buildNode({ hasError: true, errorMessage: 'This step is not connected to the entry path.' }))
    expect(screen.getByText('Configuration error')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('This step is not connected to the entry path.')
  })

  describe('leave guard', () => {
    it('lets the parent leave at once when nothing changed', async () => {
      const guardRef = createRef<NodePanelLeaveGuard>()
      renderPanel(buildNode(), { leaveGuardRef: guardRef })
      await expect(guardRef.current!.requestLeave()).resolves.toBe(true)
      expect(guardRef.current!.takeLastLeaveOutcome()).toBe('clean')
    })

    it('captures the exact unapplied keystroke for authoring context', async () => {
      const user = userEvent.setup()
      const guardRef = createRef<NodePanelLeaveGuard>()
      const onDraftDirtyChange = vi.fn()
      const { onApply } = renderPanel(
        buildNode({ custom_instructions: 'Original' }),
        { leaveGuardRef: guardRef, onDraftDirtyChange },
      )

      const field = screen.getByRole('textbox', { name: 'Instructions for this step' })
      await user.clear(field)
      await user.type(field, 'Latest unapplied text')

      expect(guardRef.current!.captureAuthoringDraft()).toEqual({
        nodeId: 'node_1',
        data: expect.objectContaining({ custom_instructions: 'Latest unapplied text' }),
        dirty: true,
      })
      expect(onApply).not.toHaveBeenCalled()
      expect(onDraftDirtyChange).toHaveBeenLastCalledWith(true)
    })

    it('asks Apply, Discard, or Keep editing when the draft is dirty', async () => {
      const user = userEvent.setup()
      const guardRef = createRef<NodePanelLeaveGuard>()
      const { onApply } = renderPanel(buildNode(), { leaveGuardRef: guardRef })

      await user.click(screen.getByRole('button', { name: 'Adjust optional checks (1)' }))
      await user.click(screen.getByRole('switch'))

      const keep = guardRef.current!.requestLeave()
      const dialog = await screen.findByRole('dialog', { name: 'Apply changes to step 2?' })
      expect(dialog).toHaveTextContent('You turned off one check. Apply them before you leave this step, or discard them.')
      await user.click(within(dialog).getByRole('button', { name: 'Keep editing' }))
      await expect(keep).resolves.toBe(false)
      expect(guardRef.current!.takeLastLeaveOutcome()).toBe('kept')
      expect(screen.getByText('Unsaved changes')).toBeInTheDocument()
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

      const discard = guardRef.current!.requestLeave()
      await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Discard' }))
      await expect(discard).resolves.toBe(true)
      expect(guardRef.current!.takeLastLeaveOutcome()).toBe('discarded')
      expect(screen.queryByText('Unsaved changes')).not.toBeInTheDocument()
      expect(onApply).not.toHaveBeenCalled()
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

      await user.click(screen.getByRole('switch'))
      const apply = guardRef.current!.requestLeave()
      await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Apply' }))
      await expect(apply).resolves.toBe(true)
      expect(guardRef.current!.takeLastLeaveOutcome()).toBe('applied')
      expect(onApply).toHaveBeenCalledTimes(1)
    })
  })
})

describe('shared flow step inspection', () => {
  it('keeps new exporter controls read-only on a shared flow', () => {
    metadataMocks.agents = extractionMetadata
    const onOutputHelp = vi.fn()
    renderPanel(buildNode({ agent_id: 'tsv_formatter', custom_instructions: 'One row per allele' }, 'output'), {
      readOnly: true,
      onOutputHelp,
      flowDefinition: { version: '1.1', entry_node_id: '', nodes: [], edges: [] },
    })
    expect(screen.getByRole('textbox', { name: 'Output instructions' })).toBeDisabled()
    expect(screen.getByRole('switch', { name: 'Export structured data directly — faster' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: 'Use selected fields' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: 'Let AI arrange the output' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Choose output fields' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Need help with your output? Chat with AI' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument()
  })

  it('allows inspecting saved revisions without changing a shared flow selection', async () => {
    metadataMocks.agents = extractionMetadata
    revisionMocks.list.mockResolvedValue({
      revisions: [{ id: 'revision-new', agent_id: 'agent-uuid', revision: 2,
        fingerprint: 'new-fingerprint', snapshot: { output_contract: { output_state: 'none' } } }],
      next_before_revision: null,
    })
    const user = userEvent.setup()
    const guard = createRef<NodePanelLeaveGuard>()
    const { onApply } = renderPanel(buildNode({ agent_id: 'ca_agent-uuid', agent_revision_id: 'revision-old' }), {
      readOnly: true, leaveGuardRef: guard,
    })
    await user.click(screen.getByRole('button', { name: 'Choose a saved revision' }))
    const revision = await screen.findByRole('radio', { name: 'Revision 2' })
    expect(revision).toBeDisabled()
    expect(guard.current?.captureAuthoringDraft().data.agent_revision_id).toBe('revision-old')
    expect(onApply).not.toHaveBeenCalled()
  })

  it('keeps instructions and checks inspectable while hiding mutation actions', async () => {
    metadataMocks.agents = extractionMetadata
    const user = userEvent.setup()
    const { onApply, onDelete } = renderPanel(buildNode({ custom_instructions: 'Shared instructions' }), { readOnly: true })
    expect(screen.getByRole('textbox', { name: 'Instructions for this step' })).toBeDisabled()
    expect(screen.getByDisplayValue('Shared instructions')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'More step actions' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /Adjust optional checks/ }))
    expect(screen.getByRole('switch')).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Output variable' }))
    expect(screen.getByRole('textbox', { name: 'Output variable name' })).toBeDisabled()
    expect(onApply).not.toHaveBeenCalled()
    expect(onDelete).not.toHaveBeenCalled()
  })

  it('shows Curation window layout controls and AI help button on curation_handoff steps', async () => {
    const user = userEvent.setup()
    const onOutputHelp = vi.fn()
    const handoffNode = buildNode({
      agent_id: 'curation_handoff',
      agent_display_name: 'Curation Handoff',
      output_key: 'curation_handoff_output',
      validation_attachments: [],
      curation_layout: {
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: ['object.attribute.widget_names'],
            hide_rules: [{ field: 'object.attribute.widget_type', values: ['Archived'] }],
          },
        ],
      },
    })
    const { onApply } = renderPanel(handoffNode, {
      onOutputHelp,
      flowDefinition: {
        version: '1.1',
        entry_node_id: 'node_0',
        nodes: [
          {
            id: 'node_custom',
            type: 'agent',
            position: { x: 0, y: 0 },
            data: {
              agent_id: 'ca_widget',
              agent_display_name: 'Widget Extractor',
              output_key: 'widget_out',
            },
          },
        ],
        edges: [],
      },
    })

    expect(screen.getByText('What should the Curation window show?')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Selected records and fields' })).toBeChecked()
    expect(screen.getByText(/Widget Extractor: 1 field, 1 hide rule \(1 value\)/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Choose fields and rows' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Need help with your layout? Chat with AI' }))
    expect(onOutputHelp).toHaveBeenCalledWith(
      'curation_handoff',
      'Curation Handoff',
      expect.stringContaining('Curation window layout'),
    )

    await user.click(screen.getByRole('radio', { name: 'All records and fields' }))
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(onApply).toHaveBeenCalledWith(
      'node_1',
      expect.objectContaining({ curation_layout: null }),
    )
  })
})
