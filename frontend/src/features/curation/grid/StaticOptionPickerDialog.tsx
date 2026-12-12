import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'

import CloseRoundedIcon from '@mui/icons-material/CloseRounded'
import SearchRoundedIcon from '@mui/icons-material/SearchRounded'
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  Divider,
  IconButton,
  InputBase,
  Radio,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { isNonScalarCurationField } from '@/features/curation/editor/FieldRow'
import {
  ScientificMarkupText,
  stripScientificMarkup,
} from '@/features/curation/scientificMarkup'
import type {
  CurationDraftField,
  DomainEnvelopeValidationFindingProjection,
} from '@/features/curation/types'
import { MONO_FONT_FAMILY } from '@/theme'

export type PickerOptionValue = string | boolean | null

export interface PickerOptionItem {
  value: PickerOptionValue
  label: string
  identifierText?: string | null
  description?: string | null
  /** Optional extra searchable text (e.g. species, synonyms, canonical term name). */
  searchText?: string | null
}

const UNSELECTED = Symbol('unselected')
type SelectionState = PickerOptionValue | typeof UNSELECTED

/**
 * Extract static dropdown options projected by the backend onto `field.metadata.options`
 * (enum definitions and boolean value labels from ALL-1915).
 *
 * Restricted to scalar fields so array/object/collection editors stay on their
 * dedicated list/composite editor paths. Optional boolean fields also expose an
 * explicit `Unset` (`null`) option matching `FieldRow`.
 */
export function extractStaticFieldOptions(
  field: CurationDraftField | null,
): PickerOptionItem[] | null {
  if (!field) {
    return null
  }
  if (isNonScalarCurationField(field)) {
    return null
  }
  const rawOptions = field.metadata?.options
  if (!Array.isArray(rawOptions) || rawOptions.length === 0) {
    return null
  }
  const parsed: PickerOptionItem[] = []
  for (const item of rawOptions) {
    if (!item || typeof item !== 'object') {
      continue
    }
    const candidate = item as Record<string, unknown>
    const value = candidate.value
    const label = candidate.label
    if ((typeof value !== 'string' && typeof value !== 'boolean') || typeof label !== 'string') {
      continue
    }
    const trimmedLabel = label.trim()
    if (!trimmedLabel) {
      continue
    }
    parsed.push({
      value,
      label: trimmedLabel,
      identifierText: typeof candidate.identifier_text === 'string' && candidate.identifier_text.trim()
        ? candidate.identifier_text.trim()
        : null,
      description: typeof candidate.description === 'string' && candidate.description.trim()
        ? candidate.description.trim()
        : null,
    })
  }
  if (parsed.length === 0) {
    return null
  }
  if (field.field_type === 'boolean' && !field.required && !parsed.some((item) => item.value === null)) {
    parsed.unshift({
      value: null,
      label: 'Unset',
      identifierText: null,
      description: null,
    })
  }
  return parsed
}

function optionKey(value: PickerOptionValue): string {
  if (value === null) {
    return 'null:unset'
  }
  return `${typeof value}:${String(value)}`
}

function sameOptionValue(left: unknown, right: PickerOptionValue): boolean {
  return left === right
}

function filterStaticOptions(
  options: readonly PickerOptionItem[],
  rawQuery: string,
  matchRawValue: boolean,
): readonly PickerOptionItem[] {
  const q = rawQuery.trim().toLowerCase()
  if (!q) {
    return options
  }
  return options.filter((option) => (
    stripScientificMarkup(option.label).toLowerCase().includes(q)
    || (matchRawValue && option.value !== null && String(option.value).toLowerCase().includes(q))
    || (option.identifierText?.toLowerCase().includes(q) ?? false)
    || (option.description?.toLowerCase().includes(q) ?? false)
    || (option.searchText?.toLowerCase().includes(q) ?? false)
  ))
}

function formatFallbackSeedValue(seedValue: unknown): string {
  if (seedValue === null || seedValue === undefined || seedValue === '') {
    return 'Unset'
  }
  return String(seedValue)
}

export interface StaticOptionPickerDialogProps {
  open: boolean
  fieldKey?: string
  fieldLabel: string
  recordLabel?: string | null
  scopeSubtitle?: string | null
  topSlot?: ReactNode
  extraFooterAction?: ReactNode
  loading?: boolean
  loadError?: string | null
  onRetryLoad?: () => void
  saveError?: string | null
  disableSave?: boolean
  showValueTag?: boolean
  remoteSearch?: boolean
  query?: string
  onQueryChange?: (nextQuery: string) => void
  searchPlaceholder?: string
  loadingMessage?: string
  emptyStateMessage?: string | null
  warningBanner?: string | null
  unsupportedMessage?: string | null
  testId?: string
  options: readonly PickerOptionItem[]
  currentValue: unknown
  seedValue?: unknown
  dirty?: boolean
  autosaveWarning?: string | null
  unresolvedAssessments?: readonly DomainEnvelopeValidationFindingProjection[]
  isSaving: boolean
  saveLabel?: string
  onClose: () => void
  onRevert?: (confirmUnresolved: boolean) => Promise<boolean>
  onSave: (value: PickerOptionValue, confirmUnresolved: boolean) => Promise<boolean>
}

export default function StaticOptionPickerDialog({
  open,
  fieldKey,
  fieldLabel,
  recordLabel = null,
  scopeSubtitle = null,
  topSlot = null,
  extraFooterAction = null,
  loading = false,
  loadError = null,
  onRetryLoad,
  saveError = null,
  disableSave = false,
  showValueTag = true,
  remoteSearch = false,
  query: controlledQuery,
  onQueryChange,
  searchPlaceholder,
  loadingMessage,
  emptyStateMessage = null,
  warningBanner = null,
  unsupportedMessage = null,
  testId = 'static-option-picker-dialog',
  options,
  currentValue,
  seedValue,
  dirty = false,
  autosaveWarning = null,
  unresolvedAssessments = [],
  isSaving,
  saveLabel,
  onClose,
  onRevert,
  onSave,
}: StaticOptionPickerDialogProps) {
  const theme = useTheme()
  const titleId = useId()
  const listRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const optionsRef = useRef(options)
  optionsRef.current = options

  const currentValueRef = useRef(currentValue)
  currentValueRef.current = currentValue

  const prevInitKeyRef = useRef<{
    open: boolean
    fieldKey: string | undefined
    loading: boolean
  }>({
    open: false,
    fieldKey: undefined,
    loading: false,
  })

  const hasUnresolvedAssessment = unresolvedAssessments.length > 0

  const [internalQuery, setInternalQuery] = useState('')
  const query = controlledQuery !== undefined ? controlledQuery : internalQuery
  const [selectedValue, setSelectedValue] = useState<SelectionState>(UNSELECTED)
  const [revertingToSeed, setRevertingToSeed] = useState(false)

  // Initialize local state only when opening the dialog, switching fieldKey,
  // or finishing an async option load. Do NOT re-initialize on currentValue
  // transitions while open, because useAutosave optimistically updates
  // field.value and rolls it back on rejection.
  useEffect(() => {
    const prev = prevInitKeyRef.current
    if (!open) {
      prevInitKeyRef.current = { open: false, fieldKey, loading }
      return
    }
    const openedOrSwitched = !prev.open || prev.fieldKey !== fieldKey
    const finishedLoading = prev.loading && !loading
    prevInitKeyRef.current = { open: true, fieldKey, loading }

    if (!openedOrSwitched && !finishedLoading) {
      return
    }

    if (openedOrSwitched) {
      if (controlledQuery === undefined) {
        setInternalQuery('')
      }
      setRevertingToSeed(false)
    }
    const matched = optionsRef.current.find((option) => sameOptionValue(currentValueRef.current, option.value))
    setSelectedValue(matched ? matched.value : UNSELECTED)
    if (openedOrSwitched && !loadError && !unsupportedMessage && (remoteSearch || !loading)) {
      inputRef.current?.focus()
    } else if (!remoteSearch && finishedLoading && !loadError && !unsupportedMessage) {
      inputRef.current?.focus()
    }
  }, [controlledQuery, fieldKey, loadError, loading, open, remoteSearch, unsupportedMessage])

  const filteredOptions = useMemo(
    () => (remoteSearch ? options : filterStaticOptions(options, query, showValueTag)),
    [options, query, remoteSearch, showValueTag],
  )

  const visibleSelectedOption = useMemo(
    () => (
      selectedValue === UNSELECTED
        ? null
        : filteredOptions.find((opt) => opt.value === selectedValue) ?? null
    ),
    [filteredOptions, selectedValue],
  )

  const seedMatchedOption = useMemo(
    () => options.find((opt) => sameOptionValue(seedValue, opt.value)) ?? null,
    [options, seedValue],
  )

  const canSave = !isSaving
    && !loading
    && !loadError
    && !unsupportedMessage
    && !disableSave
    && (revertingToSeed || visibleSelectedOption !== null)

  const handleQueryChange = (nextQuery: string) => {
    if (controlledQuery === undefined) {
      setInternalQuery(nextQuery)
    }
    onQueryChange?.(nextQuery)
    setRevertingToSeed(false)
    if (remoteSearch) {
      setSelectedValue(UNSELECTED)
      return
    }
    const nextFiltered = filterStaticOptions(options, nextQuery, showValueTag)
    if (nextFiltered.length === 1) {
      setSelectedValue(nextFiltered[0]!.value)
    } else if (
      selectedValue !== UNSELECTED
      && !nextFiltered.some((opt) => opt.value === selectedValue)
    ) {
      setSelectedValue(UNSELECTED)
    }
  }

  const handleSave = () => {
    if (!canSave) {
      return
    }
    if (revertingToSeed && onRevert) {
      void onRevert(hasUnresolvedAssessment)
      return
    }
    if (visibleSelectedOption !== null) {
      void onSave(visibleSelectedOption.value, hasUnresolvedAssessment)
    }
  }

  const syncOptionFocusAndScroll = (index: number, moveFocusToRadio: boolean) => {
    const rowElement = listRef.current?.querySelector<HTMLElement>(`[data-option-index="${index}"]`)
    rowElement?.scrollIntoView?.({ block: 'nearest' })
    if (moveFocusToRadio) {
      rowElement?.querySelector<HTMLInputElement>('input[type="radio"]')?.focus()
    }
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement | null
    if (target?.closest('[role="combobox"], [role="listbox"], select')) {
      return
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (filteredOptions.length === 0) {
        return
      }
      event.preventDefault()
      const originatedInRadioGroup = Boolean(
        listRef.current && event.target instanceof Node && listRef.current.contains(event.target),
      )
      const currentIdx = selectedValue === UNSELECTED
        ? -1
        : filteredOptions.findIndex((opt) => opt.value === selectedValue)
      const nextIdx = event.key === 'ArrowDown'
        ? (currentIdx < 0 ? 0 : (currentIdx + 1) % filteredOptions.length)
        : (currentIdx <= 0 ? filteredOptions.length - 1 : currentIdx - 1)
      const nextOption = filteredOptions[nextIdx]
      if (nextOption) {
        setSelectedValue(nextOption.value)
        setRevertingToSeed(false)
        syncOptionFocusAndScroll(nextIdx, originatedInRadioGroup)
      }
    } else if (event.key === 'Enter') {
      // Avoid hijacking Enter when focus is inside a button (Cancel / Restore / Close).
      if (target?.closest('button')) {
        return
      }
      if (canSave) {
        event.preventDefault()
        handleSave()
      }
    }
  }

  const footerSelectedNode = revertingToSeed
    ? seedMatchedOption
      ? (
        <>
          <ScientificMarkupText text={seedMatchedOption.label} />
          {' (extracted)'}
        </>
      )
      : `${formatFallbackSeedValue(seedValue)} (extracted)`
    : visibleSelectedOption
      ? <ScientificMarkupText text={visibleSelectedOption.label} />
      : 'None'

  return (
    <Dialog
      aria-labelledby={titleId}
      data-testid={testId}
      fullWidth
      maxWidth={false}
      onClose={onClose}
      open={open}
      slotProps={{
        backdrop: {
          sx: {
            backgroundColor: theme.palette.mode === 'light'
              ? 'rgba(6, 31, 57, 0.42)'
              : alpha(theme.palette.common.black, 0.68),
          },
        },
        container: {
          sx: {
            alignItems: 'flex-start',
            pt: 'min(10vh, 72px)',
          },
        },
        paper: {
          onKeyDown: handleKeyDown,
          sx: {
            width: 'min(480px, calc(100vw - 32px))',
            height: 490,
            maxHeight: 'calc(100vh - 48px)',
            m: 0,
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
            border: `1px solid ${theme.palette.mode === 'light' ? theme.palette.grey[400] : alpha(theme.palette.common.white, 0.24)}`,
            borderRadius: '10px',
            backgroundImage: 'none',
            boxShadow: theme.palette.mode === 'light'
              ? '0 20px 60px rgba(5, 31, 57, 0.28)'
              : '0 20px 60px rgba(0, 0, 0, 0.62)',
          },
        },
      }}
    >
      {/* Slim header */}
      <Stack
        direction="row"
        spacing={1.5}
        sx={{
          px: 2.25,
          py: 1.5,
          alignItems: 'center',
          justifyContent: 'space-between',
          flexShrink: 0,
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography id={titleId} noWrap sx={{ fontSize: '0.9375rem', fontWeight: 700, lineHeight: 1.25 }}>
            Edit {fieldLabel}
          </Typography>
          {recordLabel ? (
            <Typography
              noWrap
              title={stripScientificMarkup(recordLabel)}
              sx={{ fontSize: '0.75rem', color: 'text.secondary', lineHeight: 1.3, mt: 0.25 }}
            >
              <ScientificMarkupText text={recordLabel} />
            </Typography>
          ) : null}
        </Box>
        <IconButton
          aria-label="Close edit dialog"
          onClick={onClose}
          size="small"
          sx={{ height: 28, width: 28, flexShrink: 0 }}
        >
          <CloseRoundedIcon sx={{ fontSize: 18 }} />
        </IconButton>
      </Stack>

      <Divider />

      {/* Warnings & errors (only rendered when present) */}
      {(saveError || warningBanner || autosaveWarning || unresolvedAssessments.length > 0) ? (
        <Stack spacing={0.75} sx={{ px: 2.25, pt: 1.25, flexShrink: 0 }}>
          {saveError ? (
            <Alert data-testid="picker-save-error" severity="error" sx={{ py: 0.25, fontSize: '0.75rem' }}>
              {saveError}
            </Alert>
          ) : null}
          {warningBanner ? (
            <Alert data-testid="picker-current-warning" severity="warning" sx={{ py: 0.25, fontSize: '0.75rem' }}>
              {warningBanner}
            </Alert>
          ) : null}
          {autosaveWarning ? (
            <Alert severity="warning" sx={{ py: 0.25, fontSize: '0.75rem' }}>
              {autosaveWarning}
            </Alert>
          ) : null}
          {unresolvedAssessments.map((finding) => (
            <Alert key={finding.finding_id} severity="warning" sx={{ py: 0.25, fontSize: '0.75rem' }}>
              {finding.field_path}: {finding.message}
            </Alert>
          ))}
        </Stack>
      ) : null}

      {topSlot ? (
        <Box sx={{ px: 2.25, pt: 1.25, flexShrink: 0 }}>
          {topSlot}
        </Box>
      ) : null}

      {/* Filter input */}
      <Box sx={{ px: 2.25, pt: 1.25, pb: 0.875, flexShrink: 0 }}>
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.75,
            height: 36,
            px: 1.125,
            borderRadius: '6px',
            border: `1px solid ${theme.palette.divider}`,
            backgroundColor: theme.palette.mode === 'dark'
              ? alpha(theme.palette.common.white, 0.04)
              : theme.palette.background.paper,
            '&:focus-within': {
              borderColor: theme.palette.primary.main,
              boxShadow: `0 0 0 2px ${alpha(theme.palette.primary.main, 0.16)}`,
            },
          }}
        >
          <SearchRoundedIcon sx={{ fontSize: 17, color: 'text.secondary', flexShrink: 0 }} />
          <InputBase
            autoFocus
            disabled={Boolean(unsupportedMessage) || (!remoteSearch && (loading || Boolean(loadError)))}
            inputProps={{
              'aria-label': remoteSearch ? `Search ${fieldLabel}` : `Filter ${fieldLabel} values`,
            }}
            inputRef={inputRef}
            onChange={(event) => handleQueryChange(event.target.value)}
            placeholder={
              searchPlaceholder
                ?? (remoteSearch ? 'Search by term name, synonym, or ID…' : 'Filter allowed values…')
            }
            sx={{
              flex: 1,
              minWidth: 0,
              fontSize: '0.8125rem',
              '& input': { p: 0 },
            }}
            value={query}
          />
          {query ? (
            <IconButton
              aria-label="Clear filter"
              onClick={() => handleQueryChange('')}
              size="small"
              sx={{ p: 0.25, color: 'text.secondary' }}
            >
              <CloseRoundedIcon sx={{ fontSize: 15 }} />
            </IconButton>
          ) : null}
        </Box>
      </Box>

      {/* Section / scope label */}
      <Box sx={{ px: 2.25, pb: 0.5, flexShrink: 0 }}>
        <Typography
          data-testid="picker-scope-subtitle"
          sx={{
            fontSize: '0.6875rem',
            fontWeight: 600,
            color: 'text.secondary',
            letterSpacing: scopeSubtitle ? 0 : '0.03em',
            textTransform: scopeSubtitle ? 'none' : 'uppercase',
          }}
        >
          {scopeSubtitle ?? 'Allowed values'}
        </Typography>
      </Box>

      {/* Fixed-viewport scrollable radio list */}
      <Box
        aria-label={`Allowed values for ${fieldLabel}`}
        data-testid="static-option-picker-list"
        ref={listRef}
        role="radiogroup"
        sx={{
          flex: 1,
          minHeight: 0,
          overflowY: 'auto',
          px: 1.5,
          pb: 1.5,
          scrollbarWidth: 'thin',
        }}
      >
        {unsupportedMessage ? (
          <Stack
            data-testid="picker-unsupported-state"
            spacing={1}
            sx={{
              height: '100%',
              alignItems: 'center',
              justifyContent: 'center',
              px: 2,
            }}
          >
            <Alert severity="info" sx={{ width: '100%', textAlign: 'left', fontSize: '0.75rem' }}>
              {unsupportedMessage}
            </Alert>
          </Stack>
        ) : loading ? (
          <Stack
            data-testid="picker-loading-state"
            spacing={1}
            sx={{
              height: '100%',
              alignItems: 'center',
              justifyContent: 'center',
              px: 2,
            }}
          >
            <CircularProgress size={22} />
            <Typography sx={{ fontSize: '0.8125rem', color: 'text.secondary' }}>
              {loadingMessage ?? (remoteSearch ? 'Searching…' : 'Loading allowed values…')}
            </Typography>
          </Stack>
        ) : loadError ? (
          <Stack
            data-testid="picker-load-error"
            spacing={1.25}
            sx={{
              height: '100%',
              alignItems: 'center',
              justifyContent: 'center',
              px: 2,
              textAlign: 'center',
            }}
          >
            <Alert severity="error" sx={{ width: '100%', textAlign: 'left', fontSize: '0.75rem' }}>
              {loadError}
            </Alert>
            {onRetryLoad ? (
              <Button onClick={onRetryLoad} size="small" sx={{ textTransform: 'none' }} variant="outlined">
                Retry
              </Button>
            ) : null}
          </Stack>
        ) : filteredOptions.length === 0 ? (
          <Box
            sx={{
              height: '100%',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              px: 2,
              textAlign: 'center',
            }}
          >
            <Typography sx={{ fontSize: '0.8125rem', color: 'text.secondary' }}>
              {emptyStateMessage ?? (
                query.trim()
                  ? <>No matching values for &ldquo;{query.trim()}&rdquo;</>
                  : 'No allowed values available for this record'
              )}
            </Typography>
          </Box>
        ) : (
          <Stack spacing={0.25}>
            {filteredOptions.map((option, index) => {
              const checked = selectedValue !== UNSELECTED && option.value === selectedValue
              const showRawValueTag = showValueTag
                && typeof option.value === 'string'
                && option.value.trim().toLowerCase() !== stripScientificMarkup(option.label).toLowerCase()
              return (
                <Box
                  component="label"
                  data-option-index={index}
                  data-selected={checked ? 'true' : 'false'}
                  key={optionKey(option.value)}
                  sx={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 1,
                    px: 1,
                    py: 0.75,
                    borderRadius: '6px',
                    cursor: 'pointer',
                    border: '1px solid',
                    borderColor: checked
                      ? alpha(theme.palette.primary.main, 0.45)
                      : 'transparent',
                    backgroundColor: checked
                      ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.16 : 0.08)
                      : 'transparent',
                    '&:hover': {
                      backgroundColor: checked
                        ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.2 : 0.11)
                        : theme.palette.action.hover,
                    },
                  }}
                >
                  <Radio
                    checked={checked}
                    disabled={isSaving}
                    onChange={() => {
                      setSelectedValue(option.value)
                      setRevertingToSeed(false)
                    }}
                    size="small"
                    sx={{ p: 0.25, flexShrink: 0 }}
                    value={showValueTag ? optionKey(option.value) : String(index)}
                  />
                  <Stack sx={{ minWidth: 0, flex: 1 }}>
                    <Typography
                      sx={{
                        fontSize: '0.8125rem',
                        fontWeight: checked ? 600 : 400,
                        color: option.value === null ? 'text.secondary' : 'text.primary',
                        fontStyle: option.value === null ? 'italic' : 'normal',
                        lineHeight: 1.35,
                      }}
                    >
                      <ScientificMarkupText text={option.label} />
                    </Typography>
                    {option.description ? (
                      <Typography
                        noWrap
                        title={option.description}
                        sx={{ fontSize: '0.6875rem', color: 'text.secondary', lineHeight: 1.25 }}
                      >
                        {option.description}
                      </Typography>
                    ) : null}
                  </Stack>
                  {(option.identifierText || showRawValueTag) ? (
                    <Typography
                      sx={{
                        fontFamily: MONO_FONT_FAMILY,
                        fontSize: '0.6875rem',
                        color: 'text.secondary',
                        flexShrink: 0,
                      }}
                    >
                      {option.identifierText ?? String(option.value)}
                    </Typography>
                  ) : null}
                </Box>
              )
            })}
          </Stack>
        )}
      </Box>

      <Divider />

      {/* Compact 1-line footer */}
      <Stack
        direction="row"
        spacing={1}
        sx={{
          px: 2.25,
          py: 1.25,
          alignItems: 'center',
          justifyContent: 'space-between',
          flexShrink: 0,
          backgroundColor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.common.white, 0.02)
            : '#f8fafd',
        }}
      >
        <Box sx={{ minWidth: 0, flex: 1, display: 'flex', alignItems: 'center', gap: 1 }}>
          <Typography
            data-testid="static-option-picker-selected"
            noWrap
            sx={{ fontSize: '0.75rem', color: 'text.secondary' }}
          >
            Selected:{' '}
            <Box component="span" sx={{ fontWeight: 600, color: 'text.primary' }}>
              {footerSelectedNode}
            </Box>
          </Typography>
          {dirty && onRevert ? (
            <Button
              disabled={isSaving}
              onClick={() => {
                if (controlledQuery === undefined) {
                  setInternalQuery('')
                }
                onQueryChange?.('')
                setSelectedValue(seedMatchedOption ? seedMatchedOption.value : UNSELECTED)
                setRevertingToSeed(true)
              }}
              size="small"
              sx={{ fontSize: '0.75rem', textTransform: 'none', minWidth: 0, px: 0.75, flexShrink: 0 }}
              type="button"
              variant="text"
            >
              Restore extracted
            </Button>
          ) : null}
          {extraFooterAction}
        </Box>

        <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
          <Button
            disabled={isSaving}
            onClick={onClose}
            size="small"
            sx={{
              borderColor: theme.palette.divider,
              color: 'text.primary',
              textTransform: 'none',
            }}
            variant="outlined"
          >
            Cancel
          </Button>
          <Button
            color="primary"
            disabled={!canSave}
            onClick={handleSave}
            size="small"
            sx={{ textTransform: 'none' }}
            variant="contained"
          >
            {saveLabel ?? (hasUnresolvedAssessment ? 'Save and confirm' : 'Save')}
          </Button>
        </Stack>
      </Stack>
    </Dialog>
  )
}
