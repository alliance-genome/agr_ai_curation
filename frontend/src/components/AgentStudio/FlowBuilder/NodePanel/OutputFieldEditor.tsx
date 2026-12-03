import { sha256 } from '@noble/hashes/sha2.js'
import { canonicalAuthoringJson } from '../../authoringContext'
import { Fragment, useEffect, useId, useRef, useState } from 'react'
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
  FormControlLabel,
  IconButton,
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
import ArrowUpwardIcon from '@mui/icons-material/ArrowUpward'
import ArrowDownwardIcon from '@mui/icons-material/ArrowDownward'
import CloseIcon from '@mui/icons-material/Close'
import { validateFlowDraft } from '@/services/agentStudioService'
import type { FlowDraftValidationResponse } from '@/services/agentStudioService'
import type { FlowDefinition, OutputBindingView } from '../types'

type Catalog = NonNullable<FlowDraftValidationResponse['projection_fields_by_node']>
interface Column { key: string; header: string; field_ref: string; source_node_id: string }
interface Props {
  readOnly?: boolean
  direct?: boolean
  format: 'csv' | 'tsv' | 'json'
  definition: FlowDefinition
  binding?: OutputBindingView
  value: Record<string, unknown> | null
  onChange: (value: Record<string, unknown> | null) => void
}

const VALUE_TYPE_LABELS: Record<string, string> = {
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

export default function OutputFieldEditor({ format, definition, binding, value, onChange, direct = false, readOnly = false }: Props) {
  const request = useRef(0)
  const idPrefix = useId()
  const titleId = `${idPrefix}-title`
  useEffect(() => () => { request.current += 1 }, [])
  const [open, setOpen] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [catalog, setCatalog] = useState<Catalog>({})
  const [columns, setColumns] = useState<Column[]>([])
  const [search, setSearch] = useState('')
  const [base, setBase] = useState('')
  const selected = value?.selection_mode === 'selected_fields'
  const sources = binding?.status === 'bound' ? binding.sources : []
  const stale = open && base !== JSON.stringify(definition)
  const headers = columns.map((c) => c.header.trim())
  const headerCounts = headers.reduce<Map<string, number>>((counts, header) => {
    if (header) counts.set(header, (counts.get(header) || 0) + 1)
    return counts
  }, new Map())
  const invalid = headers.some((h) => !h) || new Set(headers).size !== headers.length
  const unavailable = columns.some((c) => !catalog[c.source_node_id]?.schema_fingerprint || !catalog[c.source_node_id]?.fields.some((f) => f.ref === c.field_ref))
  const trimmedSearch = search.trim().toLowerCase()
  const sourceGroups = sources.map((source) => {
    const allFields = catalog[source.sourceNodeId]?.fields || []
    const matchingFields = trimmedSearch
      ? allFields.filter((f) => `${source.sourceLabel} ${f.label} ${f.group || ''}`.toLowerCase().includes(trimmedSearch))
      : allFields
    return { source, allFields, matchingFields }
  })
  const hasAnyDeclaredFields = sourceGroups.some((group) => group.allFields.length > 0)
  const hasAnyMatchingFields = sourceGroups.some((group) => group.matchingFields.length > 0)

  function close() { request.current += 1; setOpen(false) }
  async function edit() {
    const generation = ++request.current
    setOpen(true); setLoading(true); setError(''); setSearch('')
    setBase(JSON.stringify(definition))
    setColumns(selected && Array.isArray(value.columns) ? value.columns.map((column) => ({
      key: typeof column?.key === 'string' ? column.key : '',
      header: typeof column?.header === 'string' ? column.header : typeof column?.key === 'string' ? column.key : '',
      field_ref: typeof column?.field_ref === 'string' ? column.field_ref : '',
      source_node_id: typeof column?.source_node_id === 'string' ? column.source_node_id : '',
    })) : [])
    try {
      const digest = sha256(new TextEncoder().encode(canonicalAuthoringJson(definition)))
      const fingerprint = `sha256:${Array.from(digest, (byte) => byte.toString(16).padStart(2, '0')).join('')}`
      const result = await validateFlowDraft(definition, 'pre_apply', fingerprint, fingerprint)
      if (generation === request.current) setCatalog(result.projection_fields_by_node || {})
    } catch {
      if (generation === request.current) setError('The source fields could not be loaded. Close this window and try again.')
    } finally { if (generation === request.current) setLoading(false) }
  }
  function toggle(source: string, ref: string, label: string) {
    setColumns((current) => current.some((c) => c.source_node_id === source && c.field_ref === ref)
      ? current.filter((c) => c.source_node_id !== source || c.field_ref !== ref)
      : [...current, { key: `${source}:${ref}`, header: label, field_ref: ref, source_node_id: source }])
  }
  function move(index: number, delta: number) {
    setColumns((current) => { const next = [...current]; [next[index], next[index + delta]] = [next[index + delta], next[index]]; return next })
  }
  function done() {
    if (readOnly) return
    const ids = [...new Set(columns.map((c) => c.source_node_id))]
    onChange({ format, selection_mode: 'selected_fields', row_source: 'object', row_strategy: 'wide_union',
      columns: columns.map((c) => ({ ...c, key: c.header.trim(), header: c.header.trim() })),
      selected_sources: ids.map((id) => ({ node_id: id, schema_fingerprint: catalog[id].schema_fingerprint })),
      json_shape: 'rows', missing_value: format === 'json' ? null : '',
    })
    close()
  }
  return <Box component="section" sx={{ display: 'grid', gap: 1 }}>
    <Typography sx={{ fontWeight: 600 }}>Choose how to build the file</Typography>
    {!direct && <RadioGroup value={selected ? 'selected_fields' : 'guided'} aria-label="File content mode"
      onChange={(_, mode) => { if (mode === 'selected_fields') void edit(); else onChange(null) }}>
      <FormControlLabel value="selected_fields" control={<Radio disabled={readOnly} />} label="Use selected fields" />
      <FormControlLabel value="guided" control={<Radio disabled={readOnly} />} label="Let AI arrange the output" />
    </RadioGroup>}
    <Typography variant="body2">{selected
      ? `${Array.isArray(value.columns) ? value.columns.length : 0} fields selected. These columns are fixed and values are copied from your results.`
      : direct ? 'Choose the structured fields to copy before applying this step.' : 'Describe the layout in Output instructions. AI chooses columns from the available results; the layout may vary between runs.'}</Typography>
    <Button variant={selected ? 'outlined' : 'text'} onClick={() => void edit()} disabled={readOnly || sources.length === 0}>Choose output fields</Button>
    <Dialog
      open={open}
      maxWidth="lg"
      fullWidth
      aria-labelledby={titleId}
      slotProps={{
        paper: {
          sx: {
            height: { md: 'min(86vh, 780px)' },
            maxHeight: { xs: 'calc(100% - 32px)', md: 'calc(100% - 48px)' },
            display: 'flex',
            flexDirection: 'column',
          },
        },
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1.5, py: 1.5, px: 2.5, flexShrink: 0 }}>
        <DialogTitle sx={{ p: 0 }}>Choose output fields · {format.toUpperCase()}</DialogTitle>
        {!loading && !error && (
          <Chip size="small" color="primary" variant="outlined" label={`${columns.length} selected`} />
        )}
      </Box>
      <DialogContent
        dividers
        data-testid="output-fields-dialog-content"
        sx={{
          display: 'flex',
          flexDirection: 'column',
          gap: 1.5,
          p: 0,
          minHeight: 0,
          overflowY: { xs: 'auto', md: 'hidden' },
          '@media (max-height: 680px)': {
            overflowY: 'auto',
          },
        }}
      >
        <Box sx={{ px: 2.5, pt: 1.5, pb: loading || error ? 2 : 0, display: 'grid', gap: 0.75, flexShrink: 0 }}>
          <Typography variant="body2">Choose what to include from the connected steps. Each item keeps its own row; records from different steps are never joined.</Typography>
          <Typography variant="caption" color="text.secondary">{format === 'json'
            ? 'Answers with parts stay as objects, and lists stay as arrays. Missing answers are null.'
            : 'Cells show terms and entities as "label (ID)", marked unresolved when validation did not resolve the value. For the text as found in the paper, also choose its paper-wording field. Lists share one cell; choose individual parts for separate columns. Missing answers are blank.'} Selecting a column does not make the extractor require an answer.</Typography>
          {loading && <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1, pt: 1 }}><CircularProgress size={20} /> Loading saved source fields…</Box>}
          {error && <Alert severity="error">{error}</Alert>}
          {stale && <Alert severity="warning">The flow changed while this window was open. Cancel and reopen to review its current sources.</Alert>}
        </Box>
        {!loading && !error && (
          <Box
            data-testid="output-fields-two-pane"
            sx={{
              display: 'grid',
              gridTemplateColumns: { xs: '1fr', md: 'minmax(0, 1fr) minmax(0, 1fr)' },
              gridTemplateRows: { xs: 'auto', md: 'minmax(0, 1fr)' },
              flex: { xs: '0 0 auto', md: 1 },
              minHeight: 0,
              borderTop: 1,
              borderColor: 'divider',
              overflow: { xs: 'visible', md: 'hidden' },
              '@media (max-height: 680px)': {
                gridTemplateRows: 'auto',
                flex: '0 0 auto',
                overflow: 'visible',
              },
            }}
          >
            {/* Left pane: Available fields */}
            <Box
              data-testid="available-fields-pane"
              sx={{
                display: 'flex',
                flexDirection: 'column',
                minHeight: 0,
                minWidth: 0,
                borderTopWidth: 0,
                borderLeftWidth: 0,
                borderRightWidth: { xs: 0, md: 1 },
                borderBottomWidth: { xs: 1, md: 0 },
                borderStyle: 'solid',
                borderColor: 'divider',
              }}
            >
              <Box
                sx={{
                  display: 'flex',
                  flexWrap: 'wrap',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 1.5,
                  px: 2,
                  py: 1.25,
                  minHeight: 62,
                  borderBottom: 1,
                  borderColor: 'divider',
                  bgcolor: 'background.default',
                  flexShrink: 0,
                }}
              >
                <Typography variant="subtitle2" sx={{ fontWeight: 600, whiteSpace: 'nowrap' }}>
                  Available fields
                </Typography>
                <TextField
                  size="small"
                  label="Find a field"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  sx={{ width: { xs: '100%', sm: 230 }, maxWidth: 260, bgcolor: 'background.paper', borderRadius: 1 }}
                />
              </Box>
              <Box
                data-testid="available-fields-scroll"
                sx={{
                  flex: 1,
                  minHeight: 160,
                  maxHeight: { xs: 280, md: 'none' },
                  overflowY: 'auto',
                  bgcolor: 'background.paper',
                  '@media (max-height: 680px)': {
                    maxHeight: 280,
                  },
                }}
              >
                <Table stickyHeader size="small" aria-label="Available output fields" sx={{ tableLayout: 'fixed' }}>
                  <TableHead>
                    <TableRow>
                      <TableCell sx={{ width: 68, px: 1, bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>Include</TableCell>
                      <TableCell sx={{ bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>Detail</TableCell>
                      <TableCell sx={{ width: 112, px: 1, bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>Answer format</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {trimmedSearch && hasAnyDeclaredFields && !hasAnyMatchingFields && (
                      <TableRow>
                        <TableCell colSpan={3} sx={{ py: 3, color: 'text.secondary' }}>
                          No fields match “{search.trim()}”.
                        </TableCell>
                      </TableRow>
                    )}
                    {sourceGroups.map(({ source, allFields, matchingFields }, sourceIndex) => {
                      if (trimmedSearch && allFields.length > 0 && matchingFields.length === 0) {
                        return null
                      }
                      return (
                        <Fragment key={source.sourceNodeId}>
                          <TableRow sx={{ bgcolor: 'background.default' }}>
                            <TableCell
                              colSpan={3}
                              sx={{
                                py: 0.75,
                                fontWeight: 700,
                                fontSize: '0.75rem',
                                letterSpacing: '0.04em',
                                textTransform: 'uppercase',
                                color: 'text.secondary',
                                overflowWrap: 'anywhere',
                              }}
                            >
                              {source.sourceLabel} ({matchingFields.length})
                            </TableCell>
                          </TableRow>
                          {allFields.length === 0 && (
                            <TableRow key={`${source.sourceNodeId}-empty`}>
                              <TableCell colSpan={3} sx={{ color: 'text.secondary' }}>
                                No declared fields available. Save a custom output structure or use a packaged extractor first.
                              </TableCell>
                            </TableRow>
                          )}
                          {matchingFields.map((field, fieldIndex) => {
                            const checkboxId = `${idPrefix}-field-${sourceIndex}-${fieldIndex}`
                            const isChecked = columns.some((c) => c.source_node_id === source.sourceNodeId && c.field_ref === field.ref)
                            return (
                              <TableRow key={`${source.sourceNodeId}:${field.ref}`} hover selected={isChecked}>
                                <TableCell sx={{ width: 68, px: 1, py: 0.5 }}>
                                  <Checkbox
                                    id={checkboxId}
                                    size="small"
                                    checked={isChecked}
                                    slotProps={{ input: { 'aria-label': `Include ${source.sourceLabel}: ${field.label}` } }}
                                    onChange={() => toggle(source.sourceNodeId, field.ref, sources.length > 1 ? `${source.sourceLabel} — ${field.label}` : field.label)}
                                  />
                                </TableCell>
                                <TableCell sx={{ py: 0.75, minWidth: 0 }}>
                                  <Box component="label" htmlFor={checkboxId} sx={{ display: 'block', cursor: 'pointer' }}>
                                    {field.group && (
                                      <Typography variant="caption" color="text.secondary" sx={{ display: 'block', lineHeight: 1.25, overflowWrap: 'anywhere' }}>
                                        {field.group}
                                      </Typography>
                                    )}
                                    <Typography variant="body2" sx={{ fontWeight: isChecked ? 600 : 400, overflowWrap: 'anywhere' }}>
                                      {field.label}
                                    </Typography>
                                  </Box>
                                </TableCell>
                                <TableCell sx={{ width: 112, px: 1, py: 0.75, color: 'text.secondary', overflowWrap: 'break-word' }}>
                                  <Typography variant="caption" color="text.secondary">
                                    {VALUE_TYPE_LABELS[field.value_type] || 'Value'}
                                  </Typography>
                                </TableCell>
                              </TableRow>
                            )
                          })}
                        </Fragment>
                      )
                    })}
                  </TableBody>
                </Table>
              </Box>
            </Box>

            {/* Right pane: Your output */}
            <Box
              data-testid="selected-fields-pane"
              sx={{
                display: 'flex',
                flexDirection: 'column',
                minHeight: 0,
                minWidth: 0,
                bgcolor: 'background.paper',
              }}
            >
              <Box
                sx={{
                  display: 'flex',
                  flexDirection: 'column',
                  justifyContent: 'center',
                  px: 2,
                  py: 1.25,
                  minHeight: 62,
                  borderBottom: 1,
                  borderColor: 'divider',
                  bgcolor: 'background.default',
                  flexShrink: 0,
                }}
              >
                <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                  Your output · {columns.length} fields
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  Preview of the layout, not paper data. Every selected column appears, even when no items are found.
                </Typography>
              </Box>
              {(invalid || unavailable) && (
                <Box sx={{ px: 2, pt: 1.25, display: 'grid', gap: 1, flexShrink: 0 }}>
                  {invalid && <Alert severity="error">Give each output column a different, nonempty name.</Alert>}
                  {unavailable && <Alert severity="error">Some saved fields are no longer available. Remove them below and choose from the current source fields.</Alert>}
                </Box>
              )}
              <Box
                data-testid="selected-fields-scroll"
                sx={{
                  flex: 1,
                  minHeight: 160,
                  maxHeight: { xs: 280, md: 'none' },
                  overflowY: 'auto',
                  bgcolor: 'background.paper',
                  '@media (max-height: 680px)': {
                    maxHeight: 280,
                  },
                }}
              >
                <Table stickyHeader size="small" aria-label="Selected output fields" sx={{ tableLayout: 'fixed' }}>
                  <TableHead>
                    <TableRow>
                      <TableCell sx={{ width: 44, px: 1, textAlign: 'right', bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>#</TableCell>
                      <TableCell sx={{ bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>Column name</TableCell>
                      <TableCell sx={{ width: 120, px: 1, textAlign: 'right', whiteSpace: 'nowrap', bgcolor: 'background.paper', borderBottomColor: 'divider', fontWeight: 600 }}>Actions</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {columns.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={3} sx={{ py: 3, color: 'text.secondary' }}>
                          Select fields from Available fields to build your output.
                        </TableCell>
                      </TableRow>
                    ) : columns.map((column, index) => {
                      const sourceLabel = sources.find((s) => s.sourceNodeId === column.source_node_id)?.sourceLabel || column.source_node_id || 'Unknown source'
                      const catalogField = catalog[column.source_node_id]?.fields.find((f) => f.ref === column.field_ref)
                      const isFieldUnavailable = !catalog[column.source_node_id]?.schema_fingerprint || !catalogField
                      const sourceDetail = `${sourceLabel} · ${catalogField?.label || 'Unavailable field'}`
                      const trimmedHeader = column.header.trim()
                      const hasHeaderError = !trimmedHeader || (headerCounts.get(trimmedHeader) || 0) > 1
                      return (
                        <TableRow key={`${column.source_node_id}:${column.field_ref}`} hover>
                          <TableCell sx={{ width: 44, px: 1, textAlign: 'right', color: 'text.secondary', fontVariantNumeric: 'tabular-nums', verticalAlign: 'top', pt: 1.5 }}>
                            {index + 1}
                          </TableCell>
                          <TableCell sx={{ py: 1, minWidth: 0 }}>
                            <TextField
                              fullWidth
                              size="small"
                              error={hasHeaderError}
                              value={column.header}
                              slotProps={{ htmlInput: { 'aria-label': `Column ${index + 1} name` } }}
                              onChange={(e) => setColumns((current) => current.map((c, i) => i === index ? { ...c, header: e.target.value } : c))}
                            />
                            <Typography
                              variant="caption"
                              color={isFieldUnavailable ? 'error.main' : 'text.secondary'}
                              noWrap
                              title={sourceDetail}
                              sx={{ display: 'block', mt: 0.25 }}
                            >
                              {sourceDetail}
                            </Typography>
                          </TableCell>
                          <TableCell sx={{ width: 120, px: 1, py: 1, textAlign: 'right', whiteSpace: 'nowrap', verticalAlign: 'top' }}>
                            <Box sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.25, flexWrap: 'nowrap', whiteSpace: 'nowrap' }}>
                              <Tooltip title="Move up">
                                <span>
                                  <IconButton
                                    size="small"
                                    aria-label={`Move column ${index + 1} up`}
                                    disabled={index === 0}
                                    onClick={() => move(index, -1)}
                                  >
                                    <ArrowUpwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                              <Tooltip title="Move down">
                                <span>
                                  <IconButton
                                    size="small"
                                    aria-label={`Move column ${index + 1} down`}
                                    disabled={index === columns.length - 1}
                                    onClick={() => move(index, 1)}
                                  >
                                    <ArrowDownwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                              <Tooltip title="Remove column">
                                <IconButton
                                  size="small"
                                  color="error"
                                  aria-label={`Remove column ${index + 1}`}
                                  onClick={() => setColumns((current) => current.filter((_, i) => i !== index))}
                                >
                                  <CloseIcon fontSize="small" />
                                </IconButton>
                              </Tooltip>
                            </Box>
                          </TableCell>
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              </Box>
            </Box>
          </Box>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 2.5, py: 1.5, justifyContent: 'space-between', gap: 2 }}>
        <Typography variant="caption" color="text.secondary" sx={{ display: { xs: 'none', sm: 'block' } }}>
          Rename any output column inline or reorder with Up/Down.
        </Typography>
        <Box sx={{ display: 'flex', gap: 1, ml: 'auto' }}>
          <Button onClick={close}>Cancel</Button>
          <Button variant="contained" onClick={done} disabled={loading || !!error || stale || invalid || unavailable || columns.length === 0}>Use these fields</Button>
        </Box>
      </DialogActions>
    </Dialog>
  </Box>
}
