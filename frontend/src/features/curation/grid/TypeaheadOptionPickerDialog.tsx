import { useEffect, useMemo, useRef, useState } from 'react'

import { Button, MenuItem, TextField } from '@mui/material'

import { searchCurationTypeahead } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationTypeaheadOption,
  DomainEnvelopeReviewResolvedValue,
} from '@/features/curation/types'
import {
  horizontalGridOverrideTargetName,
  horizontalGridOverrideTargetSummary,
  horizontalGridRemovableElement,
} from './horizontalGridOverride'
import StaticOptionPickerDialog, {
  type PickerOptionItem,
} from './StaticOptionPickerDialog'

const DEFAULT_DEBOUNCE_MS = 300
const DEFAULT_MIN_QUERY_CHARS = 3

export function mapTypeaheadOptionToPickerItem(option: CurationTypeaheadOption): PickerOptionItem {
  const description = option.matched_synonym
    ? `Synonym: ${option.matched_synonym}`
    : null
  return {
    value: option.candidate_key,
    label: option.label,
    identifierText: option.identifier ?? null,
    description,
    searchText: [option.label, option.identifier ?? '', ...(option.synonyms ?? [])].join(' '),
  }
}

export interface TypeaheadOptionPickerDialogProps {
  open: boolean
  sessionId: string
  envelopeId: string
  objectId: string
  envelopeRevision: number
  fieldLabel: string
  fieldPath: string
  pickerPaths: readonly string[]
  initialPickerPath?: string | null
  resolutionValues: readonly DomainEnvelopeReviewResolvedValue[]
  recordLabel?: string | null
  debounceMs?: number
  isSaving: boolean
  saveError: string | null
  onClearSaveError?: () => void
  onRevisionMismatch?: () => void | Promise<void>
  onClose: () => void
  onRemoveElement?: (value: DomainEnvelopeReviewResolvedValue, expectedRevision: number) => void
  onSave: (
    pickerPath: string,
    candidateKey: string,
    expectedRevision: number,
  ) => Promise<boolean>
}

export default function TypeaheadOptionPickerDialog({
  open,
  sessionId,
  envelopeId,
  objectId,
  envelopeRevision,
  fieldLabel,
  fieldPath,
  pickerPaths,
  initialPickerPath = null,
  resolutionValues,
  recordLabel = null,
  debounceMs,
  isSaving,
  saveError,
  onClearSaveError,
  onRevisionMismatch,
  onClose,
  onRemoveElement,
  onSave,
}: TypeaheadOptionPickerDialogProps) {
  const resolvedInitialPath = initialPickerPath && pickerPaths.includes(initialPickerPath)
    ? initialPickerPath
    : pickerPaths[0] ?? fieldPath

  const [selectedPickerPath, setSelectedPickerPath] = useState(resolvedInitialPath)
  const [query, setQuery] = useState('')
  const [initRevision, setInitRevision] = useState<number | null>(null)
  const [searchResult, setSearchResult] = useState<{
    revision: number
    options: CurationTypeaheadOption[]
  } | null>(null)
  const [minQueryChars, setMinQueryChars] = useState<number>(DEFAULT_MIN_QUERY_CHARS)
  const [serverDebounceMs, setServerDebounceMs] = useState<number>(DEFAULT_DEBOUNCE_MS)
  const [scopeLabel, setScopeLabel] = useState<string | null>(null)
  const [unsupportedReason, setUnsupportedReason] = useState<string | null>(null)
  const [currentWarning, setCurrentWarning] = useState<string | null>(null)
  const [initLoading, setInitLoading] = useState(() => Boolean(open && resolvedInitialPath))
  const [searchLoading, setSearchLoading] = useState(false)
  const [initError, setInitError] = useState<string | null>(null)
  const [searchError, setSearchError] = useState<string | null>(null)
  const [initRetryNonce, setInitRetryNonce] = useState(0)
  const [searchRetryNonce, setSearchRetryNonce] = useState(0)
  const [confirmingRemovalKey, setConfirmingRemovalKey] = useState<string | null>(null)
  const [revisionRefreshError, setRevisionRefreshError] = useState<string | null>(null)

  const initSeqRef = useRef(0)
  const searchSeqRef = useRef(0)
  const latestRevisionRef = useRef<number | null>(null)
  const mismatchNotifiedRevisionRef = useRef<number | null>(null)
  const onRevisionMismatchRef = useRef(onRevisionMismatch)
  onRevisionMismatchRef.current = onRevisionMismatch

  const effectiveDebounceMs = debounceMs ?? serverDebounceMs
  const loading = initLoading || searchLoading
  const listLoading = query.trim().length >= minQueryChars ? searchLoading : initLoading
  const loadError = initError ?? searchError
  const rawOptions = searchResult?.options ?? []
  const loadedRevision = initRevision !== null && searchResult !== null
    ? Math.max(initRevision, searchResult.revision)
    : (searchResult?.revision ?? initRevision)

  useEffect(() => {
    if (!pickerPaths.includes(selectedPickerPath)) {
      setSelectedPickerPath(resolvedInitialPath)
      setQuery('')
      setConfirmingRemovalKey(null)
    }
  }, [pickerPaths, resolvedInitialPath, selectedPickerPath])

  // Initial metadata + obsolete current-value check on open, target change, or revision change.
  useEffect(() => {
    if (!open || !selectedPickerPath) {
      setInitLoading(false)
      return
    }
    const controller = new AbortController()
    const seq = ++initSeqRef.current
    // Invalidate any in-flight search from the previous target/revision.
    searchSeqRef.current += 1
    latestRevisionRef.current = null
    setInitLoading(true)
    setInitError(null)
    setSearchError(null)
    setUnsupportedReason(null)
    setCurrentWarning(null)
    setSearchResult(null)
    setInitRevision(null)
    setRevisionRefreshError(null)
    setConfirmingRemovalKey(null)
    mismatchNotifiedRevisionRef.current = null

    void searchCurationTypeahead(
      {
        sessionId,
        envelopeId,
        objectId,
        fieldPath: selectedPickerPath,
        query: '',
        includeCurrentStatus: true,
      },
      { signal: controller.signal },
    )
      .then((response) => {
        if (controller.signal.aborted || initSeqRef.current !== seq) {
          return
        }
        const newerAlreadySeen =
          latestRevisionRef.current !== null && response.envelope_revision < latestRevisionRef.current
        if (!newerAlreadySeen) {
          latestRevisionRef.current = response.envelope_revision
          setMinQueryChars(response.min_query_chars || DEFAULT_MIN_QUERY_CHARS)
          if (typeof response.debounce_ms === 'number' && response.debounce_ms >= 0) {
            setServerDebounceMs(response.debounce_ms)
          }
          setScopeLabel(response.scope_label ?? null)
          setCurrentWarning(response.current_warning ?? null)
          if (response.status === 'unsupported') {
            setUnsupportedReason(response.unsupported_reason ?? 'Live lookup is not supported for this field.')
          }
        }
        setInitRevision((prev) => (prev === null ? response.envelope_revision : Math.max(prev, response.envelope_revision)))
        setInitLoading(false)
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || (error instanceof DOMException && error.name === 'AbortError')) {
          return
        }
        if (initSeqRef.current !== seq) {
          return
        }
        setInitError(error instanceof Error ? error.message : 'Live lookup service is temporarily unavailable.')
        setInitLoading(false)
      })

    return () => {
      controller.abort()
    }
  }, [envelopeId, envelopeRevision, initRetryNonce, objectId, open, selectedPickerPath, sessionId])

  // Debounced live remote search with AbortController cancellation.
  useEffect(() => {
    if (!open || !selectedPickerPath || unsupportedReason) {
      setSearchLoading(false)
      return
    }
    const trimmed = query.trim()
    if (trimmed.length === 0 || trimmed.length < minQueryChars) {
      searchSeqRef.current += 1
      setSearchResult(null)
      setSearchError(null)
      setSearchLoading(false)
      return
    }

    const controller = new AbortController()
    const seq = ++searchSeqRef.current
    setSearchLoading(true)
    setSearchError(null)

    const timer = window.setTimeout(() => {
      void searchCurationTypeahead(
        {
          sessionId,
          envelopeId,
          objectId,
          fieldPath: selectedPickerPath,
          query: trimmed,
          includeCurrentStatus: false,
        },
        { signal: controller.signal },
      )
        .then((response) => {
          if (controller.signal.aborted || searchSeqRef.current !== seq) {
            return
          }
          if (latestRevisionRef.current === null || response.envelope_revision >= latestRevisionRef.current) {
            latestRevisionRef.current = response.envelope_revision
          }
          setInitError(null)
          setMinQueryChars(response.min_query_chars || DEFAULT_MIN_QUERY_CHARS)
          if (typeof response.debounce_ms === 'number' && response.debounce_ms >= 0) {
            setServerDebounceMs(response.debounce_ms)
          }
          if (response.scope_label !== undefined) {
            setScopeLabel(response.scope_label ?? null)
          }
          if (response.status === 'unsupported') {
            setUnsupportedReason(response.unsupported_reason ?? 'Live lookup is not supported for this field.')
            setSearchResult({ revision: response.envelope_revision, options: [] })
          } else {
            setSearchResult({ revision: response.envelope_revision, options: response.options })
          }
          setSearchLoading(false)
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted || (error instanceof DOMException && error.name === 'AbortError')) {
            return
          }
          if (searchSeqRef.current !== seq) {
            return
          }
          setSearchResult(null)
          setSearchError(error instanceof Error ? error.message : 'Live lookup service is temporarily unavailable.')
          setSearchLoading(false)
        })
    }, effectiveDebounceMs)

    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [effectiveDebounceMs, envelopeId, envelopeRevision, initRetryNonce, minQueryChars, objectId, open, query, searchRetryNonce, selectedPickerPath, sessionId, unsupportedReason])

  const optionsRevisionMismatch = searchResult !== null && searchResult.revision !== envelopeRevision
  const revisionMismatch = (loadedRevision !== null && loadedRevision !== envelopeRevision) || optionsRevisionMismatch
  const needsWorkspaceRefresh = !loading && !loadError && loadedRevision !== null && loadedRevision > envelopeRevision

  useEffect(() => {
    if (!needsWorkspaceRefresh) {
      mismatchNotifiedRevisionRef.current = null
      return
    }
    if (mismatchNotifiedRevisionRef.current === loadedRevision) {
      return
    }
    mismatchNotifiedRevisionRef.current = loadedRevision
    const callback = onRevisionMismatchRef.current
    if (!callback) {
      return
    }
    let cancelled = false
    setRevisionRefreshError(null)
    void Promise.resolve()
      .then(() => callback())
      .catch((error: unknown) => {
        if (cancelled) {
          return
        }
        setRevisionRefreshError(
          error instanceof Error
            ? error.message
            : 'Unable to refresh this record to the latest revision.',
        )
      })
    return () => {
      cancelled = true
    }
  }, [loadedRevision, needsWorkspaceRefresh])

  const pickerItems = useMemo(
    () => rawOptions.map(mapTypeaheadOptionToPickerItem),
    [rawOptions],
  )

  const activeResolvedValue = useMemo(
    () => resolutionValues.find((value) => value.value_path === selectedPickerPath) ?? null,
    [resolutionValues, selectedPickerPath],
  )

  const removalBindingKey = useMemo(
    () => JSON.stringify([selectedPickerPath, envelopeRevision, activeResolvedValue?.stored_identity ?? null]),
    [activeResolvedValue?.stored_identity, envelopeRevision, selectedPickerPath],
  )
  const confirmingRemoval = confirmingRemovalKey === removalBindingKey

  const trimmedQuery = query.trim()
  const emptyStateMessage = trimmedQuery.length < minQueryChars
    ? `Type at least ${minQueryChars} characters to search by term name, synonym, or ID.`
    : `No matching ontology terms for "${trimmedQuery}".`

  const targetSelector = pickerPaths.length > 1 ? (
    <TextField
      disabled={isSaving}
      fullWidth
      label="Item to edit"
      onChange={(event) => {
        setSelectedPickerPath(event.target.value)
        setQuery('')
        setConfirmingRemovalKey(null)
        onClearSaveError?.()
      }}
      select
      size="small"
      value={selectedPickerPath}
    >
      {pickerPaths.map((path) => {
        const matched = resolutionValues.find((value) => value.value_path === path) ?? null
        const label = matched
          ? `${horizontalGridOverrideTargetName(fieldPath, matched) ?? fieldLabel}: ${horizontalGridOverrideTargetSummary(matched)}`
          : path
        return (
          <MenuItem key={path} value={path}>
            {label}
          </MenuItem>
        )
      })}
    </TextField>
  ) : null

  const removableAction = activeResolvedValue
    && horizontalGridRemovableElement(activeResolvedValue)
    && onRemoveElement ? (
      <Button
        color="error"
        disabled={isSaving || loading || revisionMismatch}
        onClick={() => {
          if (confirmingRemoval) {
            setConfirmingRemovalKey(null)
            onRemoveElement(activeResolvedValue, envelopeRevision)
            return
          }
          setConfirmingRemovalKey(removalBindingKey)
        }}
        size="small"
        sx={{ fontSize: '0.75rem', textTransform: 'none', minWidth: 0, px: 0.75, flexShrink: 0 }}
        type="button"
        variant="text"
      >
        {confirmingRemoval ? 'Confirm remove' : 'Remove item'}
      </Button>
    ) : null

  return (
    <StaticOptionPickerDialog
      autosaveWarning={
        revisionMismatch
          ? 'This record changed on the server. Waiting for the latest row state before saving.'
          : null
      }
      currentValue={null}
      disableSave={revisionMismatch || searchResult === null || searchResult.revision !== envelopeRevision}
      emptyStateMessage={emptyStateMessage}
      extraFooterAction={removableAction}
      fieldKey={`${objectId}:${selectedPickerPath}:${envelopeRevision}`}
      fieldLabel={fieldLabel}
      isSaving={isSaving}
      loadError={loadError ?? revisionRefreshError}
      loading={listLoading}
      loadingMessage="Searching ontology terms…"
      onClose={onClose}
      onQueryChange={(next) => {
        setQuery(next)
        onClearSaveError?.()
      }}
      onRetryLoad={() => {
        onClearSaveError?.()
        setRevisionRefreshError(null)
        mismatchNotifiedRevisionRef.current = null
        setConfirmingRemovalKey(null)
        if (!initError && query.trim().length >= minQueryChars && loadedRevision !== null) {
          setSearchRetryNonce((current) => current + 1)
        } else {
          setInitRetryNonce((current) => current + 1)
        }
      }}
      onSave={async (value) => {
        if (
          typeof value !== 'string'
          || !value
          || searchResult === null
          || searchResult.revision !== envelopeRevision
          || revisionMismatch
        ) {
          return false
        }
        setConfirmingRemovalKey(null)
        const saved = await onSave(selectedPickerPath, value, searchResult.revision)
        if (!saved && query.trim().length >= minQueryChars) {
          // Refresh signed candidate tokens cleanly after a rejected/expired save attempt.
          setSearchRetryNonce((current) => current + 1)
        }
        return saved
      }}
      open={open}
      options={pickerItems}
      query={query}
      recordLabel={recordLabel}
      remoteSearch
      saveError={saveError}
      scopeSubtitle={scopeLabel ?? 'Live ontology search'}
      searchPlaceholder="Search by term name, synonym, or ID…"
      showValueTag={false}
      testId="typeahead-option-picker-dialog"
      topSlot={targetSelector}
      unsupportedMessage={unsupportedReason}
      warningBanner={currentWarning}
    />
  )
}
