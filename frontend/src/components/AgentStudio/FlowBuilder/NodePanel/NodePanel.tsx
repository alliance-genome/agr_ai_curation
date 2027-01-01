import { getAgentExecutionRevision, selectFlowRevision } from '@/services/agentStudioService'
import DirectExportSetting from '../../DirectExportSetting'
import ExportOptionHelp from '../../ExportOptionHelp'
/**
 * NodePanel
 *
 * The one-screen panel for the selected flow node. It holds only what the
 * step owns: instructions for this step, the optional automatic checks as
 * switches, output options for formatters, the steering prompt for custom
 * validator steps, and the task instructions for the input node. Reference
 * about the agent itself (guide, envelope, prompts) lives in the Agent
 * Browser, one link away in the "About this agent" row.
 *
 * Edits are local until Apply. Cancel reverts. Leaving the step with unapplied
 * edits asks Apply, Discard, or Keep editing through the promise-based leave
 * guard the parent calls before it changes the selection.
 */

import { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react'
import type { ReactNode, Ref } from 'react'
import {
  Alert,
  Box,
  Button,
  Collapse,
  FormControlLabel,
  Link,
  Radio,
  RadioGroup,
  Switch,
  TextField,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'
import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import ExpandLessIcon from '@mui/icons-material/ExpandLess'
import LinkIcon from '@mui/icons-material/Link'
import DescriptionOutlinedIcon from '@mui/icons-material/DescriptionOutlined'

import { useAgentMetadata } from '@/contexts/AgentMetadataContext'
import { useAgentIcon } from '@/hooks/useAgentIcon'
import { MONO_FONT_FAMILY, SectionHeading } from '../../agentGuidePrimitives'
import {
  isExtractionAgentFromMetadata,
  isFileOutputFormatterAgentFromMetadata,
  isOutputFormatterAgentFromMetadata,
  isValidationAgentFromMetadata,
} from '../agentMetadataUtils'
import type { AgentBrowserRequest, AgentNode, AgentNodeData, OutputBindingView } from '../types'
import CurationLayoutEditor from './CurationLayoutEditor'
import OutputFieldEditor from './OutputFieldEditor'
import type { FlowDefinition, FlowNodeDefinition } from '../types'
import { flowNodeDataForPersistence, flowNodeTypeForPersistence } from '../types'
import AutomaticChecks from './AutomaticChecks'
import ExecutionRevisionPicker from './ExecutionRevisionPicker'
import NodePanelHeader from './NodePanelHeader'
import type { NodePanelStatus } from './NodePanelHeader'
import UnsavedEditsDialog from './UnsavedEditsDialog'
import { buildAutomaticChecksView } from './automaticChecks'
import type { NodePanelMode } from './nodePanelLayout'
import {
  BUILT_IN_TEMPLATE_VARIABLES,
  outputFileExtension,
  useNodeDraft,
} from './useNodeDraft'
import type { OutputFilenameMode } from './useNodeDraft'

export interface NodePanelLeaveGuard {
  /** Resolves true when the parent may change the selection. */
  requestLeave: () => Promise<boolean>
  captureAuthoringDraft: () => NodePanelAuthoringDraft
  takeLastLeaveOutcome: () => NodePanelLeaveOutcome
}

export type NodePanelLeaveOutcome = 'clean' | 'applied' | 'discarded' | 'kept' | null

export interface NodePanelAuthoringDraft {
  nodeId: string
  data: Partial<AgentNodeData>
  dirty: boolean
}

/** How a custom validator step is attached, derived from the flow's edges. */
export interface ValidatorAttachmentView {
  sourceLabel: string
  sourceStep: number
  /** Display name of the automatic check this step replaces, null when it adds a check. */
  replacesLabel: string | null
}

export interface NodePanelProps {
  readOnly?: boolean
  node: AgentNode
  stepNumber: number
  stepCount: number
  /** Step numbers by node id, for sentences that name other steps. */
  stepNumbersById: Record<string, number>
  flowDefinition?: FlowDefinition
  outputBinding?: OutputBindingView
  validatorAttachment?: ValidatorAttachmentView | null
  mode: NodePanelMode
  onApply: (nodeId: string, data: Partial<AgentNodeData>) => void
  onDelete: (nodeId: string) => void
  onHide: () => void
  onTaskInstructionsAuthored?: () => void
  onOpenAgent?: (request: AgentBrowserRequest) => void
  onOutputHelp?: (agentId: string, agentName: string, prompt: string) => void
  leaveGuardRef?: Ref<NodePanelLeaveGuard>
  onDraftDirtyChange?: (dirty: boolean) => void
  onDraftChange?: (draft: NodePanelAuthoringDraft | null) => void
}

type StepKind = 'input' | 'extraction' | 'validation' | 'output' | 'agent'

const KIND_LABEL: Record<StepKind, string> = {
  input: 'Task input',
  extraction: 'Extraction step',
  validation: 'Validation step',
  output: 'Output step',
  agent: 'Agent step',
}

interface PendingLeave {
  proceed: () => void
  cancel: () => void
}

function Section({ heading, action, help, children }: { heading: string; action?: ReactNode; help?: string; children: ReactNode }) {
  return (
    <Box component="section" sx={{ display: 'flex', flexDirection: 'column', gap: 0.75 }}>
      <SectionHeading action={action}>{heading}</SectionHeading>
      {children}
      {help && <Typography sx={{ fontSize: 12, color: 'text.secondary' }}>{help}</Typography>}
    </Box>
  )
}

function OptionalMark() {
  return <Box component="span" sx={{ fontSize: 12, color: 'primary.main', fontWeight: 500, textTransform: 'none', letterSpacing: 0 }}>Optional</Box>
}

const textFieldSx = { '& .MuiInputBase-root': { fontSize: 13 } } as const

function NodePanel({
  readOnly = false,
  node,
  stepNumber,
  stepCount,
  stepNumbersById,
  outputBinding,
  flowDefinition,
  validatorAttachment,
  mode,
  onApply,
  onDelete,
  onHide,
  onTaskInstructionsAuthored,
  onOpenAgent,
  onOutputHelp,
  leaveGuardRef,
  onDraftDirtyChange,
  onDraftChange,
}: NodePanelProps) {
  const { agents: agentMetadata } = useAgentMetadata()
  const icon = useAgentIcon(node.data.agent_id)
  const agentId = node.data.agent_id
  const isTaskInput = node.type === 'task_input' || agentId === 'task_input'
  const kind: StepKind = isTaskInput
    ? 'input'
    : isValidationAgentFromMetadata(agentId, agentMetadata)
      ? 'validation'
      : node.type === 'output' || isOutputFormatterAgentFromMetadata(agentId, agentMetadata)
        ? 'output'
        : isExtractionAgentFromMetadata(agentId, agentMetadata)
          ? 'extraction'
          : 'agent'
  const supportsFileOutputNaming = (node.type === 'output' && agentId.startsWith('ca_')) || isFileOutputFormatterAgentFromMetadata(agentId, agentMetadata)
  const envelopeMetadata = agentMetadata[agentId]?.domain_envelope ?? null

  const draft = useNodeDraft({ node, agentMetadata, isTaskInput, supportsFileOutputNaming })
  const [pendingLeave, setPendingLeave] = useState<PendingLeave | null>(null)
  const lastLeaveOutcomeRef = useRef<NodePanelLeaveOutcome>(null)
  const [advancedOpen, setAdvancedOpen] = useState(false)

  const revisionRequest = useRef(0)
  const [revisionPending, setRevisionPending] = useState(false)
  useEffect(() => () => { revisionRequest.current += 1 }, [node.id, agentId])
  const resetDraft = () => {
    revisionRequest.current += 1
    setRevisionPending(false)
    draft.reset()
  }
  const selectRevision = async (selection: typeof draft.values.executionSelection) => {
    if (!selection.agent_revision_id) return
    const requestId = ++revisionRequest.current
    setRevisionPending(true)
    const currentNode: FlowNodeDefinition = {
      id: node.id,
      type: flowNodeTypeForPersistence(node),
      position: node.position,
      data: { ...flowNodeDataForPersistence(node.data), ...draft.snapshotPayload() },
    }
    const definition: FlowDefinition = flowDefinition
      ? { ...flowDefinition, nodes: flowDefinition.nodes.map((item) => item.id === node.id ? currentNode : item) }
      : { version: '1.1', entry_node_id: node.id, nodes: [currentNode], edges: [] }
    try {
      const data = await selectFlowRevision(definition, node.id, selection.agent_revision_id)
      if (revisionRequest.current === requestId) draft.setRevision(data)
    } finally {
      if (revisionRequest.current === requestId) setRevisionPending(false)
    }
  }

  const checksView = useMemo(
    () => buildAutomaticChecksView(draft.values.attachments, node.data.validation_groups ?? [], envelopeMetadata),
    [draft.values.attachments, node.data.validation_groups, envelopeMetadata]
  )

  const applyDraft = useCallback((): boolean => {
    if (readOnly || revisionPending) return false
    const payload = draft.buildPayload()
    if (!payload) return false
    onApply(node.id, payload)
    if (isTaskInput) onTaskInstructionsAuthored?.()
    return true
  }, [readOnly, draft, isTaskInput, node.id, onApply, onTaskInstructionsAuthored, revisionPending])

  const requestLeave = useCallback((): Promise<boolean> => {
    lastLeaveOutcomeRef.current = null
    if (revisionPending) return Promise.resolve(false)
    if (!draft.dirty) {
      lastLeaveOutcomeRef.current = 'clean'
      return Promise.resolve(true)
    }
    return new Promise<boolean>((resolve) => {
      setPendingLeave({
        proceed: () => resolve(true),
        cancel: () => resolve(false),
      })
    })
  }, [draft.dirty, revisionPending])

  const captureAuthoringDraft = useCallback((): NodePanelAuthoringDraft => ({
    nodeId: node.id,
    data: draft.snapshotPayload(),
    dirty: draft.dirty,
  }), [draft, node.id])

  const recoverySnapshot = JSON.stringify(captureAuthoringDraft())
  useEffect(() => { onDraftChange?.(JSON.parse(recoverySnapshot)) }, [recoverySnapshot, onDraftChange])
  useEffect(() => () => onDraftChange?.(null), [onDraftChange])

  const takeLastLeaveOutcome = useCallback((): NodePanelLeaveOutcome => {
    const outcome = lastLeaveOutcomeRef.current
    lastLeaveOutcomeRef.current = null
    return outcome
  }, [])

  useImperativeHandle(
    leaveGuardRef,
    () => ({ requestLeave, captureAuthoringDraft, takeLastLeaveOutcome }),
    [captureAuthoringDraft, requestLeave, takeLastLeaveOutcome]
  )

  useEffect(() => {
    onDraftDirtyChange?.(draft.dirty)
  }, [draft.dirty, onDraftDirtyChange])

  useEffect(() => () => onDraftDirtyChange?.(false), [onDraftDirtyChange])

  // Hiding the panel unmounts it, draft included, so it goes through the same guard.
  const guardedHide = useCallback(() => {
    void requestLeave().then((leave) => {
      if (leave) onHide()
    })
  }, [onHide, requestLeave])

  const guardedOpenAgent = useCallback((request: AgentBrowserRequest) => {
    if (!onOpenAgent) return
    void requestLeave().then((leave) => {
      if (leave) onOpenAgent(request)
    })
  }, [onOpenAgent, requestLeave])

  const status: NodePanelStatus = node.data.hasError ? 'error' : draft.dirty ? 'dirty' : 'clean'
  const stepLabel = `Step ${stepNumber} of ${stepCount}`
  const stepDetail = isTaskInput
    ? 'task input'
    : agentId.startsWith('ca_')
      ? `${agentId} · ${draft.values.executionSelection.execution_receipt ? `revision ${draft.values.executionSelection.execution_receipt.revision}` : draft.values.executionSelection.agent_revision_id ? 'saved revision selected' : 'revision selection required'}`
      : `${agentId}${node.data.prompt_version ? ` v${node.data.prompt_version}` : ''}`

  const selectedRevisionId = draft.values.executionSelection.agent_revision_id
  const [pinnedOutput, setPinnedOutput] = useState<{ revision: string; format: 'csv' | 'tsv' | 'json' | null; error?: string } | null>(null)
  useEffect(() => {
    if (!agentId.startsWith('ca_') || node.type !== 'output' || !selectedRevisionId) return
    let current = true
    void getAgentExecutionRevision(agentId.slice(3), selectedRevisionId).then((revision) => {
      if (!current) return
      if (revision.id !== selectedRevisionId || revision.agent_id !== agentId.slice(3)) throw new Error('Saved exporter identity changed.')
      const formats: Record<string, 'csv' | 'tsv' | 'json'> = { csv_formatter: 'csv', tsv_formatter: 'tsv', json_formatter: 'json' }
      const format = revision.snapshot.output_contract.output_state === 'none' && revision.snapshot.tool_ids.includes('finalize_and_save')
        ? formats[revision.snapshot.template_source || ''] || null : null
      setPinnedOutput({ revision: selectedRevisionId, format })
    }).catch(() => { if (current) setPinnedOutput({ revision: selectedRevisionId, format: null, error: 'Could not load the selected exporter revision.' }) })
    return () => { current = false }
  }, [agentId, node.type, selectedRevisionId])
  const outputReady = !agentId.startsWith('ca_') || (pinnedOutput?.revision === selectedRevisionId && Boolean(pinnedOutput?.format))
  const fileExtension = outputFileExtension(agentId, pinnedOutput?.revision === selectedRevisionId ? pinnedOutput?.format : null)
  const filenamePreviewPrefix = draft.values.outputFilenameMode === 'source_pdf'
    ? '<PDF-name>'
    : draft.values.outputFilenameMode === 'custom'
      ? draft.values.outputFilenameTemplate.trim() || '<custom-prefix>'
      : '<formatter-name>'
  const filenamePreview = `${filenamePreviewPrefix}_<node>_<hash>_<trace-id>.${fileExtension}`
  const customFilenameMissing = supportsFileOutputNaming
    && draft.values.outputFilenameMode === 'custom'
    && !draft.values.outputFilenameTemplate.trim()

  const aboutSubtitle = envelopeMetadata
    ? `${node.data.agent_display_name} · guide, what it produces, automatic checks, prompts`
    : `${node.data.agent_display_name} · guide and prompts`

  return (
    <Box
      component="aside"
      aria-label={`${node.data.agent_display_name} step settings`}
      sx={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, backgroundColor: 'background.paper' }}
    >
      <NodePanelHeader
        readOnly={readOnly}
        icon={icon}
        name={node.data.agent_display_name}
        stepLabel={stepLabel}
        stepDetail={stepDetail}
        kindLabel={KIND_LABEL[kind]}
        status={status}
        errorMessage={node.data.errorMessage}
        applyDisabled={revisionPending || !draft.dirty || Boolean(draft.blockingError)}
        mode={mode}
        onApply={() => { applyDraft() }}
        onCancel={resetDraft}
        onDelete={readOnly || isTaskInput ? undefined : () => onDelete(node.id)}
        onHide={guardedHide}
      />

      <Box sx={{ flex: 1, minHeight: 0, overflow: 'auto', p: 1.75, display: 'flex', flexDirection: 'column', gap: 2 }}>
        {agentId.startsWith('ca_') && (
          <ExecutionRevisionPicker
            readOnly={readOnly}
            key={`${node.id}:${agentId}`}
            agentKey={agentId}
            selection={draft.values.executionSelection}
            onChange={selectRevision}
          />
        )}
        {kind === 'input' && (
          <Section
            heading="Task instructions"
            help="Passed to the first agent in the flow. Describe the curation task in plain words."
          >
            <TextField
              disabled={readOnly}
              fullWidth
              size="small"
              multiline
              rows={6}
              required
              placeholder="e.g., Extract every disease assertion in this paper, confirm each disease term against the ontology, and return a TSV with the supporting quote for each row."
              value={draft.values.taskInstructions}
              onChange={(event) => draft.set('taskInstructions', event.target.value)}
              error={!draft.values.taskInstructions.trim()}
              helperText={!draft.values.taskInstructions.trim() ? 'Task instructions are required.' : undefined}
              sx={textFieldSx}
              slotProps={{
                htmlInput: { 'aria-label': 'Task instructions' }
              }}
            />
          </Section>
        )}

        {kind === 'validation' && (
          <Alert
            severity="info"
            icon={<LinkIcon sx={{
              fontSize: "inherit"
            }} />}
            sx={{ py: 0.5, '& .MuiAlert-message': { fontSize: 12.5 } }}
          >
            {validatorAttachment
              ? validatorAttachment.replacesLabel
                ? <>Attaches to <strong>{validatorAttachment.sourceLabel}</strong> (step {validatorAttachment.sourceStep}) and replaces its {validatorAttachment.replacesLabel} check for this flow.</>
                : <>Attaches to <strong>{validatorAttachment.sourceLabel}</strong> (step {validatorAttachment.sourceStep}) and adds a check beside its automatic checks.</>
              : 'Not attached to an extraction step yet. Connect this validator to the validation port of an extraction step.'}
          </Alert>
        )}

        {kind === 'validation' && (
          <Section
            heading="Steering prompt"
            action={<OptionalMark />}
            help="Added to this validator's prompt for this step only."
          >
            <TextField
              disabled={readOnly}
              fullWidth
              size="small"
              multiline
              rows={4}
              placeholder="e.g., Accept a term only when its primary label appears verbatim in the evidence quote."
              value={draft.values.customInstructions}
              onChange={(event) => draft.set('customInstructions', event.target.value)}
              sx={textFieldSx}
              slotProps={{
                htmlInput: { 'aria-label': 'Steering prompt' }
              }}
            />
          </Section>
        )}

        {agentId === 'curation_handoff' && (
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
            <CurationLayoutEditor
              readOnly={readOnly}
              nodeId={node.id}
              definition={flowDefinition}
              value={draft.values.curationLayout}
              onChange={(layout) => draft.set('curationLayout', layout)}
            />
            {!readOnly && onOutputHelp && (
              <Button
                sx={{ textTransform: 'none', alignSelf: 'flex-start' }}
                onClick={() => onOutputHelp(
                  agentId,
                  node.data.agent_display_name,
                  `Help me configure the Curation window layout for the ${node.data.agent_display_name} step in this flow (internal step reference: ${node.id}; use its visible name in your reply). Ask which fields I want to see, in what order, and which records to hide. Inspect the current flow and its earlier source steps before suggesting changes, and propose a Curation window layout update for my review.`,
                )}
              >
                Need help with your layout? Chat with AI
              </Button>
            )}
          </Box>
        )}

        {(kind === 'extraction' || kind === 'agent') && (
          <Section
            heading="Instructions for this step"
            action={<OptionalMark />}
            help={
              kind === 'extraction'
                ? 'Guides extraction and quoting for this step only. These instructions cannot grant external database lookups or override locked validator rules.'
                : "Added to the agent's prompt for this flow only."
            }
          >
            <TextField
              disabled={readOnly}
              fullWidth
              size="small"
              multiline
              rows={3}
              placeholder="e.g., Only extract records named in the results section."
              value={draft.values.customInstructions}
              onChange={(event) => draft.set('customInstructions', event.target.value)}
              sx={textFieldSx}
              slotProps={{
                htmlInput: { 'aria-label': 'Instructions for this step' }
              }}
            />
          </Section>
        )}

        {(kind === 'extraction' || kind === 'agent') && (envelopeMetadata || draft.values.attachments.length > 0) && (
          <AutomaticChecks
            readOnly={readOnly}
            view={checksView}
            envelopeAgentId={agentId}
            agentMetadata={agentMetadata}
            disabled={revisionPending}
            onToggle={draft.setAttachmentsEnabled}
            onOpenAgent={onOpenAgent ? guardedOpenAgent : undefined}
          />
        )}

        {kind === 'output' && (
          outputBinding?.status === 'bound' ? (
            <Alert
              severity="info"
              icon={<DescriptionOutlinedIcon fontSize="inherit" />}
              sx={{ py: 0.5, '& .MuiAlert-message': { fontSize: 12.5 } }}
            >
              {outputBinding.sources.length === 1 ? (
                <>
                  Formats the results of <strong>{outputBinding.sources[0].sourceLabel}</strong>
                  {stepNumbersById[outputBinding.sources[0].sourceNodeId] ? ` (step ${stepNumbersById[outputBinding.sources[0].sourceNodeId]})` : ''}.
                </>
              ) : (
                <>
                  Formats the results of <strong>{outputBinding.sources.length} steps</strong> as one grouped input:{' '}
                  {outputBinding.sources.map((source) => source.sourceLabel).join(', ')}.
                </>
              )}
            </Alert>
          ) : (
            <Alert severity="error" sx={{ py: 0.5, '& .MuiAlert-message': { fontSize: 12.5 } }}>
              {outputBinding?.status === 'duplicate'
                ? 'The same source step is attached to this formatter more than once. Remove the duplicate connection.'
                : outputBinding?.status === 'incompatible'
                  ? 'This formatter is connected to an incompatible step. Connect it only to extraction results or typed validation results.'
                  : 'This formatter is not connected. Connect at least one extraction result or typed validation result.'}
            </Alert>
          )
        )}

        {kind === 'output' && draft.values.projectionPlan?.selection_mode !== 'selected_fields' && (
          <Section heading="Output">
            <Box sx={{ display: 'flex', alignItems: 'center' }}>
            <FormControlLabel
              sx={{ m: 0, gap: 0.75, '& .MuiFormControlLabel-label': { typography: 'body2' } }}
              control={(
                <Switch
                  size="small"
                  disabled={readOnly || draft.values.exportExecutionMode === 'direct'}
                  checked={draft.values.includeEvidence}
                  onChange={(event) => draft.set('includeEvidence', event.target.checked)}
                  slotProps={{ input: { role: 'switch' } }}
                />
              )}
              label="Include the supporting evidence in the output"
            />
              <ExportOptionHelp title="Supporting evidence in the output">
                <p>Ask this output step to include supporting quotes or locations in the paper when they are available.</p>
                <p>Turning this off asks the output agent to leave evidence out of this output. It does not remove the evidence saved by the extractor agents.</p>
                <p>If you choose specific output fields, those fields determine what appears in the file. Select evidence fields if you want them included.</p>
                <p>In direct export mode, this toggle is not used. The file contains the fields you selected.</p>
              </ExportOptionHelp>
            </Box>
            {draft.values.exportExecutionMode === 'direct' && <Typography variant="body2" color="text.secondary">To include evidence in direct export, select evidence fields below.</Typography>}
          </Section>
        )}

        {node.type === 'output' && agentId.startsWith('ca_') && !outputReady && <Alert severity={pinnedOutput?.error ? 'error' : 'info'}>{pinnedOutput?.error || 'Select a saved file exporter revision to configure its output.'}</Alert>}
        {kind === 'output' && supportsFileOutputNaming && outputReady && <DirectExportSetting readOnly={readOnly} value={draft.values.exportExecutionMode} onChange={(mode) => draft.set('exportExecutionMode', mode)} />}

        {kind === 'output' && supportsFileOutputNaming && outputReady && flowDefinition && <OutputFieldEditor
          readOnly={readOnly}
          direct={draft.values.exportExecutionMode === 'direct'} format={fileExtension} definition={flowDefinition} binding={outputBinding}
          value={draft.values.projectionPlan} onChange={(plan) => draft.set('projectionPlan', plan)} />}

        {kind === 'output' && (
          <Section heading="What should this output contain?" action={<OptionalMark />}
            help="Instructions for this output step only, in addition to your flow instructions. Use information collected by the earlier steps.">
            <TextField fullWidth multiline minRows={4} size="small"
              disabled={readOnly || draft.values.exportExecutionMode === 'direct'}
              label="Output instructions"
              placeholder="For example: One row per allele. Include allele name, confirmed identifier and supporting quote, in that order. Leave missing identifiers blank."
              helperText={draft.values.exportExecutionMode === 'direct' ? 'Saved but inactive. Turn off direct export to use these instructions.' : 'For a file, describe the columns and what makes one row. For chat, describe the summary or table you want.'}
              value={draft.values.customInstructions}
              onChange={(event) => draft.set('customInstructions', event.target.value)} sx={textFieldSx} />
            {draft.values.projectionPlan?.selection_mode === 'selected_fields' && <Typography variant="body2">Your selected fields control the file layout. Instructions cannot add columns or fill missing answers.</Typography>}
            {!readOnly && onOutputHelp && <Button sx={{ mt: 1, textTransform: 'none' }} onClick={() => onOutputHelp(
              agentId, node.data.agent_display_name,
              `Help me design the output for the ${node.data.agent_display_name} step in this flow (internal step reference: ${node.id}; use its visible name in your reply). Ask what columns or summary I need and what should count as one row. Inspect the current flow and its source fields before suggesting changes. Keep my current draft instructions, and propose output-step instructions for my review. If there is a saved column layout, inspect it and update it to match the agreed columns. If a requested field is not collected, explain the extraction change needed first.`,
            )}>Need help with your output? Chat with AI</Button>}
          </Section>
        )}

        {kind === 'output' && supportsFileOutputNaming && (
          <Section heading="File name">
            <RadioGroup
              aria-label="File name"
              value={draft.values.outputFilenameMode}
              onChange={(event) => draft.set('outputFilenameMode', event.target.value as OutputFilenameMode)}
              sx={{ gap: 0.25, '& .MuiFormControlLabel-label': { fontSize: 12.5 } }}
            >
              <FormControlLabel value="source_pdf" control={<Radio size="small" disabled={readOnly} />} label="Use the paper's file name (recommended)" />
              <FormControlLabel value="custom" control={<Radio size="small" disabled={readOnly} />} label="Custom prefix" />
              <FormControlLabel value="formatter_default" control={<Radio size="small" disabled={readOnly} />} label="Let the formatter decide" />
            </RadioGroup>

            <Collapse in={draft.values.outputFilenameMode === 'custom'} unmountOnExit>
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.75, pt: 0.5 }}>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5 }}>
                  {BUILT_IN_TEMPLATE_VARIABLES.map((variable) => (
                    <Button
                      key={variable}
                      disabled={readOnly}
                      size="small"
                      variant="outlined"
                      onClick={() => draft.set('outputFilenameTemplate', `${draft.values.outputFilenameTemplate}{{${variable}}}`)}
                      sx={{ textTransform: 'none', fontFamily: MONO_FONT_FAMILY, fontSize: 11, px: 0.75, py: 0, minWidth: 0 }}
                    >
                      {`{{${variable}}}`}
                    </Button>
                  ))}
                </Box>
                <TextField
              disabled={readOnly}
                  fullWidth
                  required
                  size="small"
                  label="Custom prefix"
                  placeholder="results_{{input_filename_stem}}"
                  value={draft.values.outputFilenameTemplate}
                  onChange={(event) => draft.set('outputFilenameTemplate', event.target.value)}
                  error={customFilenameMissing}
                  helperText={customFilenameMissing
                    ? 'Enter a custom prefix before applying.'
                    : 'The file extension is added automatically.'}
                  sx={textFieldSx}
                />
              </Box>
            </Collapse>

            <Typography sx={{ fontSize: 11.5, fontFamily: MONO_FONT_FAMILY, color: 'text.secondary', overflowWrap: 'anywhere' }}>
              {filenamePreview}
            </Typography>
          </Section>
        )}

        <Box>
          <Button
            size="small"
            onClick={() => setAdvancedOpen((current) => !current)}
            aria-expanded={advancedOpen}
            startIcon={advancedOpen ? <ExpandLessIcon /> : <ExpandMoreIcon />}
            sx={{ textTransform: 'none', fontSize: 12.5, px: 0.5, color: 'text.secondary' }}
          >
            Output variable
          </Button>
          <Collapse in={advancedOpen} unmountOnExit>
            <Box sx={{ pt: 0.75 }}>
              <TextField
              disabled={readOnly}
                fullWidth
                size="small"
                label="Output variable name"
                value={draft.values.outputKey}
                onChange={(event) => draft.set('outputKey', event.target.value.replace(/[^a-zA-Z0-9_]/g, '_'))}
                helperText="Names this step's saved result for later steps and exports."
                slotProps={{
                  htmlInput: { style: { fontFamily: MONO_FONT_FAMILY, fontSize: 13 } }
                }}
              />
            </Box>
          </Collapse>
        </Box>

        {kind !== 'input' && (
          <Box
            sx={{
              mt: 'auto',
              display: 'flex',
              alignItems: 'center',
              gap: 1.25,
              p: 1.25,
              border: 1,
              borderColor: 'divider',
              borderRadius: 2,
              backgroundColor: 'background.default',
            }}
          >
            <Box
              aria-hidden="true"
              sx={{
                width: 28,
                height: 28,
                borderRadius: 1.5,
                flex: 'none',
                display: 'grid',
                placeItems: 'center',
                fontSize: 14,
                backgroundColor: (theme) => alpha(theme.palette.primary.main, 0.12),
              }}
            >
              {icon}
            </Box>
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Typography sx={{ fontSize: 12.5, fontWeight: 600 }}>About this agent</Typography>
              <Typography sx={{ fontSize: 12, color: 'text.secondary', overflowWrap: 'anywhere' }}>{aboutSubtitle}</Typography>
            </Box>
            {onOpenAgent && (
              <Box sx={{ display: 'flex', gap: 1.25, flex: 'none' }}>
                <Link component="button" type="button" underline="hover" sx={{ fontSize: 12.5, fontWeight: 500 }} onClick={() => guardedOpenAgent({ agentId, tab: 'guide' })}>
                  Guide
                </Link>
                {envelopeMetadata && (
                  <Link component="button" type="button" underline="hover" sx={{ fontSize: 12.5, fontWeight: 500 }} onClick={() => guardedOpenAgent({ agentId, tab: 'envelope' })}>
                    Envelope
                  </Link>
                )}
                <Link component="button" type="button" underline="hover" sx={{ fontSize: 12.5, fontWeight: 500 }} onClick={() => guardedOpenAgent({ agentId, tab: 'prompts' })}>
                  Prompts
                </Link>
              </Box>
            )}
          </Box>
        )}
      </Box>

      <UnsavedEditsDialog
        open={pendingLeave !== null}
        stepNumber={stepNumber}
        changeSummary={draft.changeSummary}
        blockingError={draft.blockingError}
        onApply={() => {
          if (!pendingLeave) return
          if (!applyDraft()) return
          lastLeaveOutcomeRef.current = 'applied'
          setPendingLeave(null)
          pendingLeave.proceed()
        }}
        onDiscard={() => {
          if (!pendingLeave) return
          lastLeaveOutcomeRef.current = 'discarded'
          draft.reset()
          setPendingLeave(null)
          pendingLeave.proceed()
        }}
        onKeepEditing={() => {
          if (!pendingLeave) return
          lastLeaveOutcomeRef.current = 'kept'
          setPendingLeave(null)
          pendingLeave.cancel()
        }}
      />
    </Box>
  )
}

export default NodePanel
