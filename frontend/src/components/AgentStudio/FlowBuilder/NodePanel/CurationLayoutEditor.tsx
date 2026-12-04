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
  fieldFormatLabel,
  isFixedChoiceCatalogField,
  loadFlowFieldCatalog,
  moveListItem,
  type FlowFieldCatalogEntry,
  type FlowFieldCatalogMap,
} from './fieldCatalogUtils'

const DEFAULT_BUILT_IN_UNSUPPORTED_NOTE =
  'Not available for built-in agents yet. This step keeps its full view.'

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
  fieldRows: FieldRowDraft[]
  unavailableFieldRefs: string[]
  hideRules: HideRuleDraft[]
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
  if (!layout.sources.length) {
    return 'All extracted records and fields appear in the Curation window.'
  }
  const nodeNameById = new Map(
    (definition?.nodes ?? []).map((node) => [node.id, node.data.agent_display_name || node.id]),
  )
  const parts: string[] = []
  for (const source of layout.sources) {
    const stepName = nodeNameById.get(source.source_node_id) || source.source_node_id
    const fieldText = source.visible_fields === null
      ? 'all fields'
      : `${source.visible_fields.length} ${source.visible_fields.length === 1 ? 'field' : 'fields'}`
    const hideValueCount = source.hide_rules.reduce(
      (sum, rule) => sum + rule.values.filter((v) => v.trim().length > 0).length,
      0,
    )
    const ruleText = source.hide_rules.length === 0
      ? 'no hide rules'
      : `${source.hide_rules.length} hide ${source.hide_rules.length === 1 ? 'rule' : 'rules'} (${hideValueCount} ${hideValueCount === 1 ? 'value' : 'values'})`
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
    if (savedSource && savedSource.visible_fields !== null) {
      const seen = new Set<string>()
      fieldRows = []
      for (const rawRef of savedSource.visible_fields) {
        const ref = rawRef.trim()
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

    const hideRules: HideRuleDraft[] = (savedSource?.hide_rules ?? []).map((rule) => ({
      id: nextRuleId(),
      field: rule.field.trim(),
      values: [...rule.values],
      pendingValue: '',
    }))

    drafts[stepId] = {
      sourceNodeId: stepId,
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
  const [error, setError] = useState('')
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
          catalog[stepId]?.curation_layout_unsupported_reason || DEFAULT_BUILT_IN_UNSUPPORTED_NOTE,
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
    setOpen(false)
  }

  async function edit() {
    if (!definition) return
    const generation = ++request.current
    setOpen(true)
    setLoading(true)
    setError('')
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
    setSourceDrafts((current) => {
      const existing = current[stepId]
      if (!existing) return current
      return { ...current, [stepId]: updater(existing) }
    })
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
    const normalizedChoice = choice.trim().toLowerCase()
    updateHideRule(stepId, ruleId, (rule) => {
      const exists = rule.values.some((item) => item.trim().toLowerCase() === normalizedChoice)
      return {
        ...rule,
        values: exists
          ? rule.values.filter((item) => item.trim().toLowerCase() !== normalizedChoice)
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
      if (step.eligibleFields.length > 0 && !draft.fieldRows.some((row) => row.checked)) {
        return `Keep at least one field visible for ${step.label}.`
      }
      const ruleFieldByRef = new Map(step.ruleFields.map((field) => [field.ref, field]))
      for (const rule of draft.hideRules) {
        const field = ruleFieldByRef.get(rule.field)
        if (!field) {
          return `Update or remove the unavailable hide rule on ${step.label}.`
        }
        const cleanedValues = rule.values.map((v) => v.trim()).filter(Boolean)
        if (cleanedValues.length === 0) {
          return `Choose or add at least one value for the ${field.label} hide rule, or remove the rule.`
        }
        if (isFixedChoiceCatalogField(field)) {
          const allowed = new Set(
            (field.enum_values ?? []).map((choice) => choice.trim().toLowerCase()),
          )
          const invalidChoice = cleanedValues.find((v) => !allowed.has(v.toLowerCase()))
          if (invalidChoice) {
            return `Remove '${invalidChoice}' from the ${field.label} hide rule because it is no longer an available choice.`
          }
        }
      }
    }
    return ''
  }, [sourceDrafts, supportedSteps, unavailableSourceIds])

  function done() {
    if (readOnly || validationError) return
    const sources: CurationLayoutSource[] = []
    for (const step of supportedSteps) {
      const draft = sourceDrafts[step.stepId]
      if (!draft) continue
      const checkedRefs = draft.fieldRows.filter((row) => row.checked).map((row) => row.ref)
      const defaultRefs = step.eligibleFields.map((field) => field.ref)
      const isDefaultFields = checkedRefs.length === defaultRefs.length
        && checkedRefs.every((ref, idx) => ref === defaultRefs[idx])
      const hideRules: CurationLayoutHideRule[] = draft.hideRules.map((rule) => ({
        field: rule.field.trim(),
        values: rule.values.map((v) => v.trim()).filter(Boolean),
      }))
      if (!isDefaultFields || hideRules.length > 0) {
        sources.push({
          source_node_id: step.stepId,
          visible_fields: isDefaultFields ? null : checkedRefs,
          hide_rules: hideRules,
        })
      }
    }
    onChange(sources.length > 0 ? { sources } : null)
    close()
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
          : 'All extracted records and fields appear in the Curation window.'}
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
                  This saved layout refers to a step that is no longer an earlier custom-profile extraction step.
                </Typography>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                  {unavailableSourceIds.map((stepId) => (
                    <Chip
                      key={stepId}
                      size="small"
                      color="error"
                      variant="outlined"
                      label={nodeLabelById.get(stepId) || stepId}
                      onDelete={() =>
                        setUnavailableSourceIds((current) => current.filter((id) => id !== stepId))
                      }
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
                <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                  {step.label}
                </Typography>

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
                            onDelete={() => removeUnavailableField(step.stepId, ref)}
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
                        <TableCell sx={{ width: 120, fontWeight: 600 }}>Format</TableCell>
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
                                disabled={locked}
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
                            <TableCell sx={{ py: 0.75 }}>
                              <Typography variant="caption" color="text.secondary">
                                {fieldFormatLabel(field)}
                              </Typography>
                            </TableCell>
                            <TableCell sx={{ py: 0.5, textAlign: 'right', whiteSpace: 'nowrap' }}>
                              <Tooltip title="Move up">
                                <span>
                                  <IconButton
                                    size="small"
                                    aria-label={`Move ${field.label} up`}
                                    disabled={rowIndex === 0}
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
                                    disabled={rowIndex === draft.fieldRows.length - 1}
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
                      Records to hide
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      startIcon={<AddIcon />}
                      disabled={step.ruleFields.length === 0}
                      onClick={() => addHideRule(step.stepId, step.ruleFields)}
                      sx={{ textTransform: 'none' }}
                    >
                      Add a rule
                    </Button>
                  </Box>

                  {step.ruleFields.length === 0 && (
                    <Typography variant="caption" color="text.secondary">
                      This step has no text or fixed-choice fields available for hide rules.
                    </Typography>
                  )}

                  {step.ruleFields.length > 0 && draft.hideRules.length === 0 && (
                    <Typography variant="caption" color="text.secondary">
                      No hide rules. All records from this step appear in the Curation window.
                    </Typography>
                  )}

                  {draft.hideRules.map((rule, ruleIndex) => {
                    const ruleField = ruleFieldByRef.get(rule.field)
                    const fixedChoice = ruleField ? isFixedChoiceCatalogField(ruleField) : false
                    const enumValues = ruleField?.enum_values ?? []
                    const allowedChoiceSet = new Set(enumValues.map((c) => c.trim().toLowerCase()))
                    const unavailableChoices = fixedChoice
                      ? rule.values
                        .map((v, idx) => ({ value: v, idx }))
                        .filter(({ value: v }) => v.trim() && !allowedChoiceSet.has(v.trim().toLowerCase()))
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
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                          <TextField
                            select
                            size="small"
                            label="Hide records where"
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
                            sx={{ minWidth: 240, bgcolor: 'background.paper' }}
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
                          <Tooltip title="Remove rule">
                            <IconButton
                              size="small"
                              color="error"
                              aria-label={`Remove rule ${ruleIndex + 1}`}
                              onClick={() => removeHideRule(step.stepId, rule.id)}
                              sx={{ ml: 'auto' }}
                            >
                              <DeleteOutlineIcon fontSize="small" />
                            </IconButton>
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
                              <Alert severity="error">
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
                                        onDelete={() => removeRuleValue(step.stepId, rule.id, idx)}
                                      />
                                    ))}
                                  </Box>
                                </Box>
                              </Alert>
                            )}
                            <FormGroup row sx={{ gap: 0.5 }}>
                              {enumValues.map((choice) => {
                                const checked = rule.values.some(
                                  (v) => v.trim().toLowerCase() === choice.trim().toLowerCase(),
                                )
                                return (
                                  <FormControlLabel
                                    key={choice}
                                    control={(
                                      <Checkbox
                                        size="small"
                                        checked={checked}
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
                                    onDelete={() => removeRuleValue(step.stepId, rule.id, valIndex)}
                                  />
                                ))}
                              </Box>
                            )}
                            <Box sx={{ display: 'flex', gap: 1, alignItems: 'center' }}>
                              <TextField
                                size="small"
                                fullWidth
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
                                disabled={!rule.pendingValue.trim()}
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

                        {ruleField && rule.values.filter((v) => v.trim().length > 0).length === 0 && (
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
        </DialogContent>
        <DialogActions sx={{ px: 2.5, py: 1.5, justifyContent: 'space-between', gap: 2 }}>
          <Typography variant="caption" color="text.secondary">
            Hidden records stay pending in a collapsed read-only list in the Curation window.
          </Typography>
          <Box sx={{ display: 'flex', gap: 1, ml: 'auto' }}>
            <Button onClick={close}>Cancel</Button>
            <Button
              variant="contained"
              onClick={done}
              disabled={loading || Boolean(error) || stale || Boolean(validationError) || supportedSteps.length === 0}
            >
              Use this layout
            </Button>
          </Box>
        </DialogActions>
      </Dialog>
    </Box>
  )
}
