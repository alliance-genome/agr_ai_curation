import { useEffect, useId, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControlLabel,
  FormGroup,
  IconButton,
  MenuItem,
  Radio,
  RadioGroup,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import ArrowDownwardIcon from '@mui/icons-material/ArrowDownward'
import ArrowUpwardIcon from '@mui/icons-material/ArrowUpward'
import DeleteOutlineIcon from '@mui/icons-material/DeleteOutlined'
import LockOutlinedIcon from '@mui/icons-material/LockOutlined'
import { projectExecutableFlowGraph } from '../executableFlowGraph'
import type {
  CurationLayoutHideRule,
  CurationLayoutSource,
  FlowCurationLayout,
  FlowDefinition,
} from '../types'
import {
  fixedChoiceValues,
  isFixedChoiceCatalogField,
  loadFlowFieldCatalog,
  moveListItem,
  validateFlowDraftCandidate,
  type FlowFieldCatalogEntry,
  type FlowFieldCatalogMap,
} from './fieldCatalogUtils'

const DEFAULT_UNSUPPORTED_NOTE =
  'This step does not use a saved output structure. It keeps its full view.'

export const EXACT_WORDING_RULE_NOTE =
  'Only this exact wording is matched. The extractor may word this field differently between papers.'

interface FieldRowDraft {
  ref: string
  checked: boolean
}

interface HideRuleDraft {
  id: string
  field: string
  values: string[]
  pendingValue: string
}

interface SourceDraft {
  sourceNodeId: string
  hadExplicitVisibleFields: boolean
  hideSupportingRows: boolean
  fieldRows: FieldRowDraft[]
  unavailableFieldRefs: string[]
  hideRules: HideRuleDraft[]
}

function enumChoiceMatches(left: string, right: string): boolean {
  const a = left.trim()
  const b = right.trim()
  if (!a || !b) return false
  return a.toLowerCase() === b.toLowerCase() || a.toUpperCase() === b.toUpperCase()
}

function effectiveRuleValues(rule: HideRuleDraft, fixedChoice: boolean): string[] {
  const cleaned = rule.values.map((v) => v.trim()).filter(Boolean)
  if (fixedChoice) return cleaned
  const pending = rule.pendingValue.trim()
  if (!pending) return cleaned
  const normalizedPending = pending.toLowerCase()
  if (cleaned.some((item) => item.toLowerCase() === normalizedPending)) {
    return cleaned
  }
  return [...cleaned, pending]
}

export interface CurationLayoutEditorProps {
  readOnly?: boolean
  nodeId: string
  definition?: FlowDefinition
  value: FlowCurationLayout | null
  onChange: (value: FlowCurationLayout | null) => void
}

function humanizeFieldRef(ref: string): string {
  const stripped = ref.replace(/^object\.attribute\./, '').replace(/^detail_/, '')
  const words = stripped.replaceAll('_', ' ').trim()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : ref
}

function summarizeCurationLayout(
  layout: FlowCurationLayout,
  definition?: FlowDefinition,
): string {
  const sources = Array.isArray(layout.sources) ? layout.sources : []
  if (!sources.length) {
    return 'All primary records and fields appear in the Curation window. Clean supporting reference rows on built-in packs move to Hidden records automatically (blocking rows stay visible).'
  }
  const nodeNameById = new Map(
    (definition?.nodes ?? []).map((node) => [node.id, node.data.agent_display_name || node.id]),
  )
  const parts: string[] = []
  for (const source of sources) {
    const stepName = nodeNameById.get(source.source_node_id) || source.source_node_id
    const visibleFields = Array.isArray(source.visible_fields) ? source.visible_fields : null
    const fieldText = visibleFields === null
      ? 'all fields'
      : visibleFields.length === 0
        ? 'Object column only'
        : `${visibleFields.length} ${visibleFields.length === 1 ? 'field' : 'fields'}`
    const hideRules = Array.isArray(source.hide_rules) ? source.hide_rules : []
    const hideValueCount = hideRules.reduce(
      (sum, rule) => sum + (Array.isArray(rule.values) ? rule.values : []).filter((v) => v.trim().length > 0).length,
      0,
    )
    const ruleText = hideRules.length === 0
      ? 'no hide rules'
      : `${hideRules.length} hide ${hideRules.length === 1 ? 'rule' : 'rules'} (${hideValueCount} ${hideValueCount === 1 ? 'value' : 'values'})`
    parts.push(`${stepName}: ${fieldText}, ${ruleText}`)
  }
  return parts.join('; ') + '.'
}

function earlierSourceStepIds(definition: FlowDefinition, handoffNodeId: string): string[] {
  const graph = projectExecutableFlowGraph(
    definition.nodes.map((node) => ({
      id: node.id,
      type: node.type,
      data: node.data,
    })),
    definition.edges.map((edge) => ({
      id: edge.id,
      source: edge.source,
      target: edge.target,
      role: edge.role ?? 'control_flow',
      satisfies_binding_id: edge.satisfies_binding_id,
      replaces_attachment_id: edge.replaces_attachment_id,
    })),
    definition.entry_node_id,
    '1.1',
  )
  const handoffIndex = graph.ordered_control_node_ids.indexOf(handoffNodeId)
  if (handoffIndex <= 0) return []
  return graph.ordered_control_node_ids.slice(0, handoffIndex)
}

function isSupportedCatalogEntry(catalog: FlowFieldCatalogMap[string] | undefined): boolean {
  if (!catalog) return false
  if (catalog.curation_layout_supported === true) return true
  if (catalog.curation_layout_supported === false) return false
  return catalog.fields.some((field) => field.curation_column_eligible)
}

function eligibleColumnsForCatalog(catalog: FlowFieldCatalogMap[string] | undefined): FlowFieldCatalogEntry[] {
  if (!catalog) return []
  return catalog.fields.filter((field) => field.curation_column_eligible === true)
}

function eligibleRuleFieldsForCatalog(catalog: FlowFieldCatalogMap[string] | undefined): FlowFieldCatalogEntry[] {
  if (!catalog) return []
  return catalog.fields.filter((field) => field.curation_rule_eligible === true)
}

function buildInitialSourceDrafts(
  supportedStepIds: string[],
  catalog: FlowFieldCatalogMap,
  savedLayout: FlowCurationLayout | null,
  nextRuleId: () => string,
): { drafts: Record<string, SourceDraft>; unavailableSourceIds: string[] } {
  const savedBySource = new Map<string, CurationLayoutSource>(
    (savedLayout?.sources ?? []).map((source) => [source.source_node_id, source]),
  )
  const supportedSet = new Set(supportedStepIds)
  const unavailableSourceIds = (savedLayout?.sources ?? [])
    .map((source) => source.source_node_id)
    .filter((id) => !supportedSet.has(id))

  const drafts: Record<string, SourceDraft> = {}
  for (const stepId of supportedStepIds) {
    const eligibleFields = eligibleColumnsForCatalog(catalog[stepId])
    const eligibleByRef = new Map(eligibleFields.map((field) => [field.ref, field]))
    const savedSource = savedBySource.get(stepId)

    let fieldRows: FieldRowDraft[]
    const unavailableFieldRefs: string[] = []
    const hadExplicitVisibleFields = Boolean(savedSource && Array.isArray(savedSource.visible_fields))
    if (savedSource && Array.isArray(savedSource.visible_fields)) {
      const seen = new Set<string>()
      fieldRows = []
      for (const rawRef of savedSource.visible_fields) {
        const ref = typeof rawRef === 'string' ? rawRef.trim() : ''
        if (!ref || seen.has(ref)) continue
        seen.add(ref)
        if (eligibleByRef.has(ref)) {
          fieldRows.push({ ref, checked: true })
        } else {
          unavailableFieldRefs.push(ref)
        }
      }
      for (const field of eligibleFields) {
        if (!seen.has(field.ref)) {
          fieldRows.push({ ref: field.ref, checked: Boolean(field.curation_locked) })
        }
      }
    } else {
      fieldRows = eligibleFields.map((field) => ({ ref: field.ref, checked: true }))
    }

    const savedRules = Array.isArray(savedSource?.hide_rules) ? savedSource.hide_rules : []
    const hideRules: HideRuleDraft[] = savedRules.map((rule) => ({
      id: nextRuleId(),
      field: typeof rule.field === 'string' ? rule.field.trim() : '',
      values: Array.isArray(rule.values) ? [...rule.values] : [],
      pendingValue: '',
    }))

    drafts[stepId] = {
      sourceNodeId: stepId,
      hadExplicitVisibleFields,
      hideSupportingRows: Boolean(savedSource && catalog[stepId]?.curation_has_supporting_rows),
      fieldRows,
      unavailableFieldRefs,
      hideRules,
    }
  }
  return { drafts, unavailableSourceIds }
}

export default function CurationLayoutEditor({
  readOnly = false,
  nodeId,
  definition,
  value,
  onChange,
}: CurationLayoutEditorProps) {
  const request = useRef(0)
  const ruleCounter = useRef(0)
  const idPrefix = useId()
  const titleId = `${idPrefix}-title`
  useEffect(() => () => { request.current += 1 }, [])

  const [open, setOpen] = useState(false)
  const [loading, setLoading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [submitError, setSubmitError] = useState('')
  const [catalog, setCatalog] = useState<FlowFieldCatalogMap>({})
  const [base, setBase] = useState('')
  const [sourceDrafts, setSourceDrafts] = useState<Record<string, SourceDraft>>({})
  const [unavailableSourceIds, setUnavailableSourceIds] = useState<string[]>([])

  const selected = value !== null
  const nextRuleId = () => `rule_${++ruleCounter.current}`

  const nodeLabelById = useMemo(
    () => new Map((definition?.nodes ?? []).map((node) => [node.id, node.data.agent_display_name || node.id])),
    [definition],
  )

  const earlierSteps = useMemo(() => {
    if (!definition) return []
    return earlierSourceStepIds(definition, nodeId)
      .filter((stepId) => Boolean(catalog[stepId]))
      .map((stepId) => ({
        stepId,
        label: nodeLabelById.get(stepId) || stepId,
        supported: isSupportedCatalogEntry(catalog[stepId]),
        unsupportedReason:
          catalog[stepId]?.curation_layout_unsupported_reason || DEFAULT_UNSUPPORTED_NOTE,
        hasSupportingRows: Boolean(catalog[stepId]?.curation_has_supporting_rows),
        eligibleFields: eligibleColumnsForCatalog(catalog[stepId]),
        ruleFields: eligibleRuleFieldsForCatalog(catalog[stepId]),
      }))
  }, [catalog, definition, nodeId, nodeLabelById])

  const supportedSteps = useMemo(
    () => earlierSteps.filter((step) => step.supported),
    [earlierSteps],
  )

  const stale = open && Boolean(definition) && base !== JSON.stringify(definition)

  function close() {
    request.current += 1
    setSubmitting(false)
    setSubmitError('')
    setOpen(false)
  }

  async function edit() {
    if (!definition) return
    const generation = ++request.current
    setOpen(true)
    setLoading(true)
    setSubmitting(false)
    setError('')
    setSubmitError('')
    setBase(JSON.stringify(definition))
    try {
      const loadedCatalog = await loadFlowFieldCatalog(definition)
      if (generation !== request.current) return
      setCatalog(loadedCatalog)
      const orderedEarlier = earlierSourceStepIds(definition, nodeId)
        .filter((stepId) => Boolean(loadedCatalog[stepId]))
      const supportedIds = orderedEarlier.filter((stepId) => isSupportedCatalogEntry(loadedCatalog[stepId]))
      const initial = buildInitialSourceDrafts(supportedIds, loadedCatalog, value, nextRuleId)
      setSourceDrafts(initial.drafts)
      setUnavailableSourceIds(initial.unavailableSourceIds)
    } catch {
      if (generation === request.current) {
        setError('The source fields could not be loaded. Close this window and try again.')
      }
    } finally {
      if (generation === request.current) setLoading(false)
    }
  }

  function updateSourceDraft(stepId: string, updater: (draft: SourceDraft) => SourceDraft) {
    request.current += 1
    setSubmitting(false)
    setSubmitError('')
    setSourceDrafts((current) => {
      const existing = current[stepId]
      if (!existing) return current
      return { ...current, [stepId]: updater(existing) }
    })
  }

  function removeUnavailableSource(stepId: string) {
    request.current += 1
    setSubmitting(false)
    setSubmitError('')
    setUnavailableSourceIds((current) => current.filter((id) => id !== stepId))
  }

  function toggleField(stepId: string, ref: string, locked: boolean) {
    if (locked) return
    updateSourceDraft(stepId, (draft) => ({
      ...draft,
      fieldRows: draft.fieldRows.map((row) => (
        row.ref === ref ? { ...row, checked: !row.checked } : row
      )),
    }))
  }

  function moveField(stepId: string, index: number, delta: number) {
    updateSourceDraft(stepId, (draft) => ({
      ...draft,
      fieldRows: moveListItem(draft.fieldRows, index, delta),
    }))
  }

  function removeUnavailableField(stepId: string, ref: string) {
    updateSourceDraft(stepId, (draft) => ({
      ...draft,
      unavailableFieldRefs: draft.unavailableFieldRefs.filter((item) => item !== ref),
    }))
  }

  function addHideRule(stepId: string, ruleFields: FlowFieldCatalogEntry[]) {
    if (!ruleFields.length) return
    updateSourceDraft(stepId, (draft) => {
      const usedFields = new Set(draft.hideRules.map((rule) => rule.field))
      const firstUnused = ruleFields.find((field) => !usedFields.has(field.ref)) ?? ruleFields[0]
      return {
        ...draft,
        hideRules: [
          ...draft.hideRules,
          { id: nextRuleId(), field: firstUnused.ref, values: [], pendingValue: '' },
        ],
      }
    })
  }

  function updateHideRule(
    stepId: string,
    ruleId: string,
    updater: (rule: HideRuleDraft) => HideRuleDraft,
  ) {
    updateSourceDraft(stepId, (draft) => ({
      ...draft,
      hideRules: draft.hideRules.map((rule) => (rule.id === ruleId ? updater(rule) : rule)),
    }))
  }

  function removeHideRule(stepId: string, ruleId: string) {
    updateSourceDraft(stepId, (draft) => ({
      ...draft,
      hideRules: draft.hideRules.filter((rule) => rule.id !== ruleId),
    }))
  }

  function toggleEnumChoice(stepId: string, ruleId: string, choice: string) {
    updateHideRule(stepId, ruleId, (rule) => {
      const exists = rule.values.some((item) => enumChoiceMatches(item, choice))
      return {
        ...rule,
        values: exists
          ? rule.values.filter((item) => !enumChoiceMatches(item, choice))
          : [...rule.values, choice],
      }
    })
  }

  function addTextRuleValue(stepId: string, ruleId: string) {
    updateHideRule(stepId, ruleId, (rule) => {
      const trimmed = rule.pendingValue.trim()
      if (!trimmed) return { ...rule, pendingValue: '' }
      const normalized = trimmed.toLowerCase()
      if (rule.values.some((item) => item.trim().toLowerCase() === normalized)) {
        return { ...rule, pendingValue: '' }
      }
      return {
        ...rule,
        values: [...rule.values, trimmed],
        pendingValue: '',
      }
    })
  }

  function removeRuleValue(stepId: string, ruleId: string, valueIndex: number) {
    updateHideRule(stepId, ruleId, (rule) => ({
      ...rule,
      values: rule.values.filter((_, idx) => idx !== valueIndex),
    }))
  }

  const anotherHandoffHasLayout = useMemo(
    () => Boolean(
      definition?.nodes.some(
        (node) =>
          node.id !== nodeId
          && node.data.agent_id === 'curation_handoff'
          && node.data.curation_layout != null,
      ),
    ),
    [definition, nodeId],
  )

  const validationError = useMemo(() => {
    if (unavailableSourceIds.length > 0) {
      return 'Remove unavailable steps from the saved layout before saving.'
    }
    for (const step of supportedSteps) {
      const draft = sourceDrafts[step.stepId]
      if (!draft) continue
      if (draft.unavailableFieldRefs.length > 0) {
        return `Remove unavailable fields from ${step.label} before saving.`
      }
      const ruleFieldByRef = new Map(step.ruleFields.map((field) => [field.ref, field]))
      for (const rule of draft.hideRules) {
        const field = ruleFieldByRef.get(rule.field)
        if (!field) {
          return `Update or remove the unavailable hide rule on ${step.label}.`
        }
        const fixedChoice = isFixedChoiceCatalogField(field)
        const cleanedValues = effectiveRuleValues(rule, fixedChoice)
        if (cleanedValues.length === 0) {
          return `Choose or add at least one value for the ${field.label} hide rule, or remove the rule.`
        }
      }
    }
    return ''
  }, [sourceDrafts, supportedSteps, unavailableSourceIds])

  function buildNextLayout(): FlowCurationLayout | null {
    const sources: CurationLayoutSource[] = []
    for (const step of supportedSteps) {
      const draft = sourceDrafts[step.stepId]
      if (!draft) continue
      const checkedRefs = draft.fieldRows.filter((row) => row.checked).map((row) => row.ref)
      const defaultRefs = step.eligibleFields.map((field) => field.ref)
      const isDefaultFields = checkedRefs.length === defaultRefs.length
        && checkedRefs.every((ref, idx) => ref === defaultRefs[idx])
      const keepExplicitVisibleFields = !isDefaultFields || draft.hadExplicitVisibleFields
      const ruleFieldByRef = new Map(step.ruleFields.map((field) => [field.ref, field]))
      const hideRules: CurationLayoutHideRule[] = draft.hideRules.map((rule) => {
        const field = ruleFieldByRef.get(rule.field)
        const fixedChoice = field ? isFixedChoiceCatalogField(field) : false
        return {
          field: rule.field.trim(),
          values: effectiveRuleValues(rule, fixedChoice),
        }
      })
      if (keepExplicitVisibleFields || hideRules.length > 0 || (step.hasSupportingRows && draft.hideSupportingRows)) {
        sources.push({
          source_node_id: step.stepId,
          visible_fields: keepExplicitVisibleFields ? checkedRefs : null,
          hide_rules: hideRules,
        })
      }
    }
    return sources.length > 0 ? { sources } : null
  }

  async function done() {
    if (readOnly || validationError || submitting || !definition) return
    const nextLayout = buildNextLayout()
    if (nextLayout === null) {
      onChange(null)
      close()
      return
    }
    if (anotherHandoffHasLayout) {
      setSubmitError(
        'Only one Curation Handoff step in a flow can set a Curation window layout. Open the extra Curation Handoff step and switch it back to all records and fields.',
      )
      return
    }
    const generation = ++request.current
    setSubmitting(true)
    setSubmitError('')
    const candidateDefinition: FlowDefinition = {
      ...definition,
      nodes: definition.nodes.map((node) => (
        node.id === nodeId
          ? { ...node, data: { ...node.data, curation_layout: nextLayout } }
          : node
      )),
    }
    try {
      const validation = await validateFlowDraftCandidate(candidateDefinition)
      if (generation !== request.current) return
      const layoutError = (validation.findings ?? []).find(
        (finding) =>
          finding.severity === 'error'
          && (
            finding.code.startsWith('curation_layout_')
            || finding.path === `flow_definition.nodes.${nodeId}.data.curation_layout`
          ),
      )
      if (layoutError) {
        setSubmitError(layoutError.message)
        return
      }
      onChange(nextLayout)
      close()
    } catch {
      if (generation === request.current) {
        setSubmitError('Could not verify this layout with the server. Try again.')
      }
    } finally {
      if (generation === request.current) setSubmitting(false)
    }
  }

  return (
    <Box component="section" sx={{ display: 'grid', gap: 1 }}>
      <Typography sx={{ fontWeight: 600 }}>What should the Curation window show?</Typography>
      <RadioGroup
        aria-label="What should the Curation window show?"
        value={selected ? 'selected' : 'all'}
        onChange={(_, mode) => {
          if (mode === 'selected') {
            void edit()
          } else {
            onChange(null)
          }
        }}
      >
        <FormControlLabel
          value="all"
          control={<Radio size="small" disabled={readOnly} />}
          label="All records and fields"
        />
        <FormControlLabel
          value="selected"
          control={<Radio size="small" disabled={readOnly || !definition} />}
          label="Selected records and fields"
        />
      </RadioGroup>
      <Typography variant="body2" color="text.secondary">
        {selected && value
          ? summarizeCurationLayout(value, definition)
          : 'All primary records and fields appear in the Curation window. Clean supporting reference rows on built-in packs move to Hidden records automatically (blocking rows stay visible).'}
      </Typography>
      {selected && (
        <Button
          variant="outlined"
          size="small"
          onClick={() => void edit()}
          disabled={readOnly || !definition}
          sx={{ justifySelf: 'start', textTransform: 'none' }}
        >
          Choose fields and rows
        </Button>
      )}

      <Dialog
        open={open}
        maxWidth="md"
        fullWidth
        aria-labelledby={titleId}
        slotProps={{
          paper: {
            sx: {
              maxHeight: { xs: 'calc(100% - 32px)', md: 'calc(100% - 48px)' },
              display: 'flex',
              flexDirection: 'column',
            },
          },
        }}
      >
        <DialogTitle id={titleId} sx={{ py: 1.5, px: 2.5 }}>
          Choose fields and rows for the Curation window
        </DialogTitle>
        <DialogContent
          dividers
          sx={{
            display: 'flex',
            flexDirection: 'column',
            gap: 2,
            px: 2.5,
            py: 2,
            minHeight: 0,
            overflowY: 'auto',
          }}
        >
          <Typography variant="body2" color="text.secondary">
            Choose which fields appear, their order, and which records to hide for future runs. Earlier sessions keep their layout. The Object column always stays first.
          </Typography>

          {loading && (
            <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <CircularProgress size={20} /> Loading saved source fields…
            </Box>
          )}
          {error && <Alert severity="error">{error}</Alert>}
          {stale && (
            <Alert severity="warning">
              The flow changed while this window was open. Cancel and reopen to review its current steps.
            </Alert>
          )}

          {!loading && !error && unavailableSourceIds.length > 0 && (
            <Alert severity="error">
              <Box sx={{ display: 'grid', gap: 0.75 }}>
                <Typography variant="body2">
                  This saved layout refers to a step that is no longer an earlier supported extraction step.
                </Typography>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                  {unavailableSourceIds.map((stepId) => (
                    <Chip
                      key={stepId}
                      size="small"
                      color="error"
                      variant="outlined"
                      label={nodeLabelById.get(stepId) || stepId}
                      onDelete={submitting ? undefined : () => removeUnavailableSource(stepId)}
                    />
                  ))}
                </Box>
              </Box>
            </Alert>
          )}

          {!loading && !error && earlierSteps.length === 0 && (
            <Alert severity="info">
              Connect an extraction step before this Curation Handoff step to choose fields and hide rules.
            </Alert>
          )}

          {!loading && !error && earlierSteps.map((step) => {
            if (!step.supported) {
              return (
                <Box
                  key={step.stepId}
                  data-testid={`curation-layout-unsupported-${step.stepId}`}
                  sx={{
                    p: 1.75,
                    border: 1,
                    borderColor: 'divider',
                    borderRadius: 1.5,
                    bgcolor: 'action.disabledBackground',
                    opacity: 0.72,
                    display: 'grid',
                    gap: 0.5,
                  }}
                >
                  <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                    {step.label}
                  </Typography>
                  <Typography variant="body2" color="text.secondary">
                    {step.unsupportedReason}
                  </Typography>
                </Box>
              )
            }

            const draft = sourceDrafts[step.stepId]
            if (!draft) return null
            const fieldByRef = new Map(step.eligibleFields.map((field) => [field.ref, field]))
            const ruleFieldByRef = new Map(step.ruleFields.map((field) => [field.ref, field]))
            const checkedRefs = draft.fieldRows.filter((row) => row.checked).map((row) => row.ref)
            const defaultRefs = step.eligibleFields.map((field) => field.ref)
            const isDefaultFields = checkedRefs.length === defaultRefs.length
              && checkedRefs.every((ref, idx) => ref === defaultRefs[idx])
            const stepHasCustomLayout = !isDefaultFields
              || draft.hadExplicitVisibleFields
              || draft.hideRules.length > 0

            return (
              <Box
                key={step.stepId}
                data-testid={`curation-layout-source-${step.stepId}`}
                sx={{
                  border: 1,
                  borderColor: 'divider',
                  borderRadius: 1.5,
                  p: 2,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 1.75,
                }}
              >
                <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1 }}>
                  <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                    {step.label}
                  </Typography>
                  {(stepHasCustomLayout || draft.hideSupportingRows) && (
                    <Button
                      size="small"
                      variant="text"
                      disabled={submitting}
                      sx={{ textTransform: 'none' }}
                      onClick={() => updateSourceDraft(step.stepId, () => ({
                        sourceNodeId: step.stepId,
                        hadExplicitVisibleFields: false,
                        hideSupportingRows: false,
                        fieldRows: step.eligibleFields.map((field) => ({ ref: field.ref, checked: true })),
                        unavailableFieldRefs: [],
                        hideRules: [],
                      }))}
                    >
                      Reset to default
                    </Button>
                  )}
                </Box>

                {step.hasSupportingRows && (
                  <Alert severity="info" sx={{ py: 0.5 }}>
                    <FormControlLabel
                      control={(
                        <Checkbox
                          size="small"
                          checked={stepHasCustomLayout || draft.hideSupportingRows}
                          disabled={stepHasCustomLayout || submitting}
                          onChange={(_, checked) => updateSourceDraft(step.stepId, (current) => ({
                            ...current,
                            hideSupportingRows: checked,
                          }))}
                        />
                      )}
                      label={(
                        <Typography variant="body2">
                          Hide clean supporting reference rows in Hidden records (blocking rows stay visible and submit links are preserved)
                        </Typography>
                      )}
                      sx={{ m: 0 }}
                    />
                  </Alert>
                )}

                {draft.unavailableFieldRefs.length > 0 && (
                  <Alert severity="error">
                    <Box sx={{ display: 'grid', gap: 0.75 }}>
                      <Typography variant="body2">
                        Some saved fields are no longer available on {step.label}. Remove them before saving.
                      </Typography>
                      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                        {draft.unavailableFieldRefs.map((ref) => (
                          <Chip
                            key={ref}
                            size="small"
                            color="error"
                            variant="outlined"
                            label={humanizeFieldRef(ref)}
                            onDelete={submitting ? undefined : () => removeUnavailableField(step.stepId, ref)}
                          />
                        ))}
                      </Box>
                    </Box>
                  </Alert>
                )}

                <Box>
                  <Typography variant="subtitle2" sx={{ fontWeight: 600, mb: 0.75 }}>
                    Fields and column order
                  </Typography>
                  <Table
                    size="small"
                    aria-label={`${step.label} fields`}
                    sx={{ border: 1, borderColor: 'divider', borderRadius: 1 }}
                  >
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ width: 64, fontWeight: 600 }}>Show</TableCell>
                        <TableCell sx={{ fontWeight: 600 }}>Field</TableCell>
                        <TableCell sx={{ width: 96, textAlign: 'right', fontWeight: 600 }}>Order</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {draft.fieldRows.map((row, rowIndex) => {
                        const field = fieldByRef.get(row.ref)
                        if (!field) return null
                        const locked = Boolean(field.curation_locked)
                        const lockReason = field.curation_lock_reason || 'Required field'
                        const checkboxId = `${idPrefix}-${step.stepId}-field-${rowIndex}`
                        return (
                          <TableRow key={row.ref} hover selected={row.checked}>
                            <TableCell sx={{ py: 0.5 }}>
                              <Checkbox
                                id={checkboxId}
                                size="small"
                                checked={locked ? true : row.checked}
                                disabled={locked || submitting}
                                slotProps={{
                                  input: { 'aria-label': `Show ${step.label}: ${field.label}` },
                                }}
                                onChange={() => toggleField(step.stepId, row.ref, locked)}
                              />
                            </TableCell>
                            <TableCell sx={{ py: 0.75 }}>
                              <Box
                                component="label"
                                htmlFor={checkboxId}
                                sx={{
                                  display: 'block',
                                  cursor: locked ? 'default' : 'pointer',
                                }}
                              >
                                <Typography variant="body2" sx={{ fontWeight: row.checked ? 600 : 400 }}>
                                  {field.label}
                                </Typography>
                                {locked && (
                                  <Typography
                                    variant="caption"
                                    color="text.secondary"
                                    sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.5 }}
                                  >
                                    <LockOutlinedIcon sx={{ fontSize: 13 }} />
                                    {lockReason}
                                  </Typography>
                                )}
                              </Box>
                            </TableCell>
                            <TableCell sx={{ py: 0.5, textAlign: 'right', whiteSpace: 'nowrap' }}>
                              <Tooltip title="Move up">
                                <span>
                                  <IconButton
                                    size="small"
                                    aria-label={`Move ${field.label} up`}
                                    disabled={rowIndex === 0 || submitting}
                                    onClick={() => moveField(step.stepId, rowIndex, -1)}
                                  >
                                    <ArrowUpwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                              <Tooltip title="Move down">
                                <span>
                                  <IconButton
                                    size="small"
                                    aria-label={`Move ${field.label} down`}
                                    disabled={rowIndex === draft.fieldRows.length - 1 || submitting}
                                    onClick={() => moveField(step.stepId, rowIndex, 1)}
                                  >
                                    <ArrowDownwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                            </TableCell>
                          </TableRow>
                        )
                      })}
                    </TableBody>
                  </Table>
                </Box>

                <Divider />

                <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.25 }}>
                  <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1 }}>
                    <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                      Hide rows when
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      startIcon={<AddIcon />}
                      disabled={step.ruleFields.length === 0 || submitting}
                      onClick={() => addHideRule(step.stepId, step.ruleFields)}
                      sx={{ textTransform: 'none' }}
                    >
                      Add a rule
                    </Button>
                  </Box>

                  {step.ruleFields.length === 0 && (
                    <Typography variant="caption" color="text.secondary">
                      This step has no text, choice, or yes/no fields available for hide rules.
                    </Typography>
                  )}

                  {step.ruleFields.length > 0 && draft.hideRules.length === 0 && (
                    <Typography variant="caption" color="text.secondary">
                      No hide rules. All primary records from this step appear in the Curation window.
                    </Typography>
                  )}

                  {draft.hideRules.map((rule, ruleIndex) => {
                    const ruleField = ruleFieldByRef.get(rule.field)
                    const fixedChoice = ruleField ? isFixedChoiceCatalogField(ruleField) : false
                    const enumValues = ruleField ? fixedChoiceValues(ruleField) : []
                    const unavailableChoices = fixedChoice
                      ? rule.values
                        .map((v, idx) => ({ value: v, idx }))
                        .filter(({ value: v }) => v.trim() && !enumValues.some((choice) => enumChoiceMatches(v, choice)))
                      : []

                    return (
                      <Box
                        key={rule.id}
                        data-testid={`curation-hide-rule-${step.stepId}-${ruleIndex}`}
                        sx={{
                          p: 1.5,
                          border: 1,
                          borderColor: 'divider',
                          borderRadius: 1,
                          bgcolor: 'background.default',
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 1.25,
                        }}
                      >
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                          <Typography variant="body2" color="text.secondary">
                            Hide row if
                          </Typography>
                          <TextField
                            select
                            size="small"
                            aria-label="Hide row if field"
                            disabled={submitting}
                            value={rule.field}
                            onChange={(event) => {
                              const nextField = event.target.value
                              updateHideRule(step.stepId, rule.id, (current) => ({
                                ...current,
                                field: nextField,
                                values: [],
                                pendingValue: '',
                              }))
                            }}
                            sx={{ minWidth: 220, bgcolor: 'background.paper' }}
                          >
                            {!ruleField && rule.field && (
                              <MenuItem value={rule.field}>
                                {humanizeFieldRef(rule.field)} (unavailable)
                              </MenuItem>
                            )}
                            {step.ruleFields.map((field) => (
                              <MenuItem key={field.ref} value={field.ref}>
                                {field.label}
                              </MenuItem>
                            ))}
                          </TextField>
                          <Typography variant="body2" color="text.secondary">
                            is:
                          </Typography>
                          <Tooltip title="Remove rule">
                            <span>
                              <IconButton
                                size="small"
                                color="error"
                                disabled={submitting}
                                aria-label={`Remove rule ${ruleIndex + 1}`}
                                onClick={() => removeHideRule(step.stepId, rule.id)}
                                sx={{ ml: 'auto' }}
                              >
                                <DeleteOutlineIcon fontSize="small" />
                              </IconButton>
                            </span>
                          </Tooltip>
                        </Box>

                        {!ruleField && (
                          <Alert severity="error">
                            This field is no longer available for hide rules. Choose another field or remove this rule.
                          </Alert>
                        )}

                        {ruleField && fixedChoice && (
                          <Box sx={{ display: 'grid', gap: 0.75 }}>
                            {unavailableChoices.length > 0 && (
                              <Alert severity="warning">
                                <Box sx={{ display: 'grid', gap: 0.5 }}>
                                  <Typography variant="body2">
                                    {ruleField.label} no longer offers these saved choices. Remove them before saving.
                                  </Typography>
                                  <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                                    {unavailableChoices.map(({ value: choice, idx }) => (
                                      <Chip
                                        key={`${choice}-${idx}`}
                                        size="small"
                                        color="error"
                                        variant="outlined"
                                        label={choice}
                                        onDelete={submitting ? undefined : () => removeRuleValue(step.stepId, rule.id, idx)}
                                      />
                                    ))}
                                  </Box>
                                </Box>
                              </Alert>
                            )}
                            <FormGroup row sx={{ gap: 0.5 }}>
                              {enumValues.map((choice) => {
                                const checked = rule.values.some(
                                  (v) => enumChoiceMatches(v, choice),
                                )
                                return (
                                  <FormControlLabel
                                    key={choice}
                                    control={(
                                      <Checkbox
                                        size="small"
                                        checked={checked}
                                        disabled={submitting}
                                        onChange={() => toggleEnumChoice(step.stepId, rule.id, choice)}
                                      />
                                    )}
                                    label={choice}
                                  />
                                )
                              })}
                            </FormGroup>
                          </Box>
                        )}

                        {ruleField && !fixedChoice && (
                          <Box sx={{ display: 'grid', gap: 1 }}>
                            {rule.values.length > 0 && (
                              <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                                {rule.values.map((val, valIndex) => (
                                  <Chip
                                    key={`${val}-${valIndex}`}
                                    size="small"
                                    label={val}
                                    onDelete={submitting ? undefined : () => removeRuleValue(step.stepId, rule.id, valIndex)}
                                  />
                                ))}
                              </Box>
                            )}
                            <Box sx={{ display: 'flex', gap: 1, alignItems: 'center' }}>
                              <TextField
                                size="small"
                                fullWidth
                                disabled={submitting}
                                placeholder="Type an exact value to hide"
                                value={rule.pendingValue}
                                slotProps={{
                                  htmlInput: { 'aria-label': `Exact value to hide for ${ruleField.label}` },
                                }}
                                onChange={(event) =>
                                  updateHideRule(step.stepId, rule.id, (current) => ({
                                    ...current,
                                    pendingValue: event.target.value,
                                  }))
                                }
                                onKeyDown={(event) => {
                                  if (event.key === 'Enter') {
                                    event.preventDefault()
                                    addTextRuleValue(step.stepId, rule.id)
                                  }
                                }}
                                sx={{ bgcolor: 'background.paper' }}
                              />
                              <Button
                                size="small"
                                variant="outlined"
                                disabled={!rule.pendingValue.trim() || submitting}
                                onClick={() => addTextRuleValue(step.stepId, rule.id)}
                                sx={{ textTransform: 'none', flexShrink: 0 }}
                              >
                                Add value
                              </Button>
                            </Box>
                            <Typography variant="caption" color="text.secondary">
                              {EXACT_WORDING_RULE_NOTE}
                            </Typography>
                          </Box>
                        )}

                        {ruleField && effectiveRuleValues(rule, fixedChoice).length === 0 && (
                          <Typography variant="caption" color="error">
                            Choose or add at least one value, or remove this rule.
                          </Typography>
                        )}
                      </Box>
                    )
                  })}
                </Box>
              </Box>
            )
          })}

          {!loading && !error && validationError && (
            <Alert severity="error">{validationError}</Alert>
          )}
          {!loading && !error && submitError && (
            <Alert severity="error">{submitError}</Alert>
          )}
        </DialogContent>
        <DialogActions sx={{ px: 2.5, py: 1.5, justifyContent: 'space-between', gap: 2 }}>
          <Typography variant="caption" color="text.secondary">
            Hidden records stay pending in a collapsed read-only list in the Curation window.
          </Typography>
          <Box sx={{ display: 'flex', gap: 1, ml: 'auto' }}>
            <Button onClick={close} disabled={submitting}>Cancel</Button>
            <Button
              variant="contained"
              onClick={() => void done()}
              disabled={
                loading
                || submitting
                || Boolean(error)
                || stale
                || Boolean(validationError)
                || (supportedSteps.length === 0 && value === null)
              }
            >
              Use this layout
            </Button>
          </Box>
        </DialogActions>
      </Dialog>
    </Box>
  )
}
