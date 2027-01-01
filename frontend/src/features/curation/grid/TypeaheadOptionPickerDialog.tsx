import { useEffect, useMemo, useRef, useState } from 'react'

import {
  Box,
  Button,
  FormControlLabel,
  MenuItem,
  Stack,
  Switch,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from '@mui/material'

import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import { searchCurationTypeahead } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationTypeaheadOption,
  CurationTypeaheadRouteOption,
  DomainEnvelopeReviewResolvedValue,
  ValidationCandidateMatch,
} from '@/features/curation/types'
import CandidateMatchList from './CandidateMatchList'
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
  const subtitle = typeof option.details?.subtitle === 'string' && option.details.subtitle.trim()
    ? option.details.subtitle.trim()
    : null
  const description = option.matched_synonym
    ? (subtitle ? `Synonym: ${option.matched_synonym} · ${subtitle}` : `Synonym: ${option.matched_synonym}`)
    : subtitle
  return {
    value: option.candidate_key,
    label: option.label,
    identifierText: option.identifier ?? null,
    description,
    searchText: [option.label, option.identifier ?? '', subtitle ?? '', ...(option.synonyms ?? [])].join(' '),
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
  candidateMatches?: readonly ValidationCandidateMatch[]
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
  candidateMatches = [],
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
  const resolvedInitialPath = initialPickerPath !== null && pickerPaths.includes(initialPickerPath)
    ? initialPickerPath
    : pickerPaths[0] ?? fieldPath

  const [selectedPickerPath, setSelectedPickerPath] = useState(resolvedInitialPath)
  const effectiveRequestFieldPath = selectedPickerPath || fieldPath
  const [query, setQuery] = useState('')
  const [scopeChoice, setScopeChoice] = useState<string | null>(null)
  const [routeChoice, setRouteChoice] = useState<string | null>(null)
  const [controlSelectionNonce, setControlSelectionNonce] = useState(0)
  const [initRevision, setInitRevision] = useState<number | null>(null)
  const [searchResult, setSearchResult] = useState<{
    revision: number
    options: CurationTypeaheadOption[]
  } | null>(null)
  const [minQueryChars, setMinQueryChars] = useState<number>(DEFAULT_MIN_QUERY_CHARS)
  const [serverDebounceMs, setServerDebounceMs] = useState<number>(DEFAULT_DEBOUNCE_MS)
  const [scopeLabel, setScopeLabel] = useState<string | null>(null)
  const [scopeToggleLabel, setScopeToggleLabel] = useState<string | null>(null)
  const [scopeToggleActive, setScopeToggleActive] = useState<boolean>(false)
  const [scopeToggleChoice, setScopeToggleChoice] = useState<string | null>(null)
  const [availableRoutes, setAvailableRoutes] = useState<CurationTypeaheadRouteOption[]>([])
  const [activeRoute, setActiveRoute] = useState<string | null>(null)
  const [unsupportedReason, setUnsupportedReason] = useState<string | null>(null)
  const [currentWarning, setCurrentWarning] = useState<string | null>(null)
  const [initLoading, setInitLoading] = useState(() => Boolean(open && effectiveRequestFieldPath))
  const [searchLoading, setSearchLoading] = useState(false)
  const [initError, setInitError] = useState<string | null>(null)
  const [searchError, setSearchError] = useState<string | null>(null)
  const [initRetryNonce, setInitRetryNonce] = useState(0)
  const [searchRetryNonce, setSearchRetryNonce] = useState(0)
  const [confirmingRemovalKey, setConfirmingRemovalKey] = useState<string | null>(null)
  const [revisionRefreshError, setRevisionRefreshError] = useState<string | null>(null)

  const initSeqRef = useRef(0)
  const searchSeqRef = useRef(0)
  const controlEpochRef = useRef(0)
  const lastDispatchedControlNonceRef = useRef(0)
  const latestRevisionRef = useRef<number | null>(null)
  const mismatchNotifiedRevisionRef = useRef<number | null>(null)
  const scopeChoiceRef = useRef<string | null>(scopeChoice)
  scopeChoiceRef.current = scopeChoice
  const routeChoiceRef = useRef<string | null>(routeChoice)
  routeChoiceRef.current = routeChoice
  const onRevisionMismatchRef = useRef(onRevisionMismatch)
  onRevisionMismatchRef.current = onRevisionMismatch

  const effectiveDebounceMs = debounceMs ?? serverDebounceMs
  const loading = initLoading || searchLoading
  const listLoading = query.trim().length >= minQueryChars ? searchLoading : initLoading
  const loadError = initError ?? searchError
  const loadedRevision = initRevision !== null && searchResult !== null
    ? Math.max(initRevision, searchResult.revision)
    : (searchResult?.revision ?? initRevision)

  useEffect(() => {
    if (!pickerPaths.includes(selectedPickerPath)) {
      setSelectedPickerPath(resolvedInitialPath)
      setQuery('')
      setScopeChoice(null)
      setRouteChoice(null)
      setConfirmingRemovalKey(null)
    }
  }, [pickerPaths, resolvedInitialPath, selectedPickerPath])

  // Initial metadata + obsolete current-value check on open, target change, or revision change.
  useEffect(() => {
    if (!open || !effectiveRequestFieldPath) {
      setInitLoading(false)
      return
    }
    const controller = new AbortController()
    const seq = ++initSeqRef.current
    const startControlEpoch = controlEpochRef.current
    const sentScopeChoice = scopeChoiceRef.current
    const sentRouteChoice = routeChoiceRef.current
    // Record that init already covers the current control selection so Effect 2 does not
    // send a duplicate empty-query metadata request on revision bump or retry.
    lastDispatchedControlNonceRef.current = controlSelectionNonce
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
        fieldPath: effectiveRequestFieldPath,
        query: '',
        scopeChoice: sentScopeChoice,
        routeChoice: sentRouteChoice,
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
        const controlsStillMatch =
          controlEpochRef.current === startControlEpoch
          && scopeChoiceRef.current === sentScopeChoice
          && routeChoiceRef.current === sentRouteChoice
        if (!newerAlreadySeen) {
          latestRevisionRef.current = response.envelope_revision
          setCurrentWarning(response.current_warning ?? null)
          if (controlsStillMatch) {
            setMinQueryChars(response.min_query_chars || DEFAULT_MIN_QUERY_CHARS)
            if (typeof response.debounce_ms === 'number' && response.debounce_ms >= 0) {
              setServerDebounceMs(response.debounce_ms)
            }
            setScopeLabel(response.scope_label ?? null)
            setScopeToggleLabel(response.scope_toggle_label ?? null)
            setScopeToggleActive(Boolean(response.scope_toggle_active))
            setScopeToggleChoice(response.scope_toggle_choice ?? null)
            setAvailableRoutes(response.available_routes ?? [])
            setActiveRoute(response.active_route ?? null)
            if (response.status === 'unsupported') {
              setUnsupportedReason(response.unsupported_reason ?? 'Live lookup is not supported for this field.')
            }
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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectiveRequestFieldPath, envelopeId, envelopeRevision, initRetryNonce, objectId, open, sessionId])

  // Debounced live remote search (and scope/route metadata refresh) with AbortController cancellation.
  useEffect(() => {
    if (!open || !effectiveRequestFieldPath || unsupportedReason) {
      setSearchLoading(false)
      return
    }
    const trimmed = query.trim()
    if (trimmed.length === 0 || trimmed.length < minQueryChars) {
      const needsControlMetadataRefresh = controlSelectionNonce > lastDispatchedControlNonceRef.current
      if (!needsControlMetadataRefresh) {
        searchSeqRef.current += 1
        setSearchResult(null)
        setSearchError(null)
        setSearchLoading(false)
        return
      }
      lastDispatchedControlNonceRef.current = controlSelectionNonce
      const controller = new AbortController()
      const seq = ++searchSeqRef.current
      setSearchResult(null)
      setSearchError(null)
      setSearchLoading(true)
      void searchCurationTypeahead(
        {
          sessionId,
          envelopeId,
          objectId,
          fieldPath: effectiveRequestFieldPath,
          query: '',
          scopeChoice,
          routeChoice,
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
          setScopeLabel(response.scope_label ?? null)
          setScopeToggleLabel(response.scope_toggle_label ?? null)
          setScopeToggleActive(Boolean(response.scope_toggle_active))
          setScopeToggleChoice(response.scope_toggle_choice ?? null)
          if (response.available_routes !== undefined) {
            setAvailableRoutes(response.available_routes)
          }
          if (response.active_route !== undefined) {
            setActiveRoute(response.active_route ?? null)
          }
          if (response.status === 'unsupported') {
            setUnsupportedReason(response.unsupported_reason ?? 'Live lookup is not supported for this field.')
          }
          setInitRevision((prev) => (prev === null ? response.envelope_revision : Math.max(prev, response.envelope_revision)))
          setSearchLoading(false)
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted || (error instanceof DOMException && error.name === 'AbortError')) {
            return
          }
          if (searchSeqRef.current !== seq) {
            return
          }
          setSearchError(error instanceof Error ? error.message : 'Live lookup service is temporarily unavailable.')
          setSearchLoading(false)
        })
      return () => {
        controller.abort()
      }
    }

    lastDispatchedControlNonceRef.current = controlSelectionNonce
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
          fieldPath: effectiveRequestFieldPath,
          query: trimmed,
          scopeChoice,
          routeChoice,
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
          if (response.scope_toggle_label !== undefined) {
            setScopeToggleLabel(response.scope_toggle_label ?? null)
          }
          if (response.scope_toggle_active !== undefined) {
            setScopeToggleActive(Boolean(response.scope_toggle_active))
          }
          if (response.scope_toggle_choice !== undefined) {
            setScopeToggleChoice(response.scope_toggle_choice ?? null)
          }
          if (response.available_routes !== undefined) {
            setAvailableRoutes(response.available_routes)
          }
          if (response.active_route !== undefined) {
            setActiveRoute(response.active_route ?? null)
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
  }, [controlSelectionNonce, effectiveDebounceMs, effectiveRequestFieldPath, envelopeId, envelopeRevision, initRetryNonce, minQueryChars, objectId, open, query, routeChoice, scopeChoice, searchRetryNonce, sessionId, unsupportedReason])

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
    () => (searchResult?.options ?? []).map(mapTypeaheadOptionToPickerItem),
    [searchResult],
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
    ? `Type at least ${minQueryChars} characters to search by name, synonym, or ID.`
    : `No matching records for "${trimmedQuery}".`

  const targetSelector = pickerPaths.length > 1 ? (
    <TextField
      disabled={isSaving}
      fullWidth
      label="Item to edit"
      onChange={(event) => {
        setSelectedPickerPath(event.target.value)
        setQuery('')
        setScopeChoice(null)
        setRouteChoice(null)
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

  const effectiveRouteValue = routeChoice ?? activeRoute ?? availableRoutes[0]?.value ?? ''

  const scopeAndRouteControls = (availableRoutes.length > 1 || scopeToggleLabel) ? (
    <Stack
      direction="row"
      spacing={1}
      sx={{
        alignItems: 'center',
        flexWrap: 'wrap',
        justifyContent: 'space-between',
      }}
      useFlexGap
    >
      {availableRoutes.length > 1 ? (
        <ToggleButtonGroup
          aria-label="Lookup target type"
          data-testid="typeahead-route-selector"
          disabled={isSaving}
          exclusive
          onChange={(_event, nextRoute: string | null) => {
            if (!nextRoute || nextRoute === effectiveRouteValue) {
              return
            }
            controlEpochRef.current += 1
            setRouteChoice(nextRoute)
            setActiveRoute(nextRoute)
            setControlSelectionNonce((current) => current + 1)
            setUnsupportedReason(null)
            setSearchResult(null)
            setSearchError(null)
            onClearSaveError?.()
          }}
          size="small"
          value={effectiveRouteValue}
        >
          {availableRoutes.map((route) => (
            <ToggleButton
              key={route.value}
              sx={{ py: 0.25, px: 1.125, fontSize: '0.75rem', textTransform: 'none' }}
              value={route.value}
            >
              {route.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      ) : null}
      {scopeToggleLabel ? (
        <FormControlLabel
          control={(
            <Switch
              checked={scopeToggleActive}
              data-testid="typeahead-scope-toggle"
              disabled={isSaving}
              onChange={() => {
                const priorChoice = scopeChoice ?? 'default'
                const nextActive = !scopeToggleActive
                const nextChoice = scopeToggleChoice ?? (nextActive ? 'all' : 'default')
                controlEpochRef.current += 1
                setScopeChoice(nextChoice)
                setScopeToggleActive(nextActive)
                setScopeToggleChoice(priorChoice)
                setControlSelectionNonce((current) => current + 1)
                setUnsupportedReason(null)
                setSearchResult(null)
                setSearchError(null)
                onClearSaveError?.()
              }}
              size="small"
            />
          )}
          label={scopeToggleLabel}
          slotProps={{ typography: { sx: { fontSize: '0.75rem', color: 'text.secondary' } } }}
          sx={{ ml: 0, mr: 0 }}
        />
      ) : null}
    </Stack>
  ) : null

  const validatorContext = activeResolvedValue
    && (activeResolvedValue.validator_explanation || activeResolvedValue.validator_curator_message) ? (
      <Stack data-testid="typeahead-validator-context" spacing={0.25}>
        {activeResolvedValue.validator_explanation ? (
          <Typography color="text.secondary" sx={{ fontSize: '0.75rem', lineHeight: 1.35 }}>
            <Box component="span" sx={{ fontWeight: 700 }}>Validator explanation: </Box>
            {activeResolvedValue.validator_explanation}
          </Typography>
        ) : null}
        {activeResolvedValue.validator_curator_message ? (
          <Typography color="text.secondary" sx={{ fontSize: '0.75rem', lineHeight: 1.35 }}>
            <Box component="span" sx={{ fontWeight: 700 }}>Validator message: </Box>
            {activeResolvedValue.validator_curator_message}
          </Typography>
        ) : null}
      </Stack>
    ) : null

  const candidateSuggestions = candidateMatches.length > 0 ? (
    <CandidateMatchList
      actionHint="Click a candidate to search"
      candidates={candidateMatches}
      disabled={isSaving}
      key={`${objectId}:${selectedPickerPath}`}
      maxVisible={3}
      onSelectCandidate={(candidate) => {
        const searchValue = candidate.identifier
          ?? (candidate.label ? stripScientificMarkup(candidate.label) : '')
        if (!searchValue) {
          return
        }
        setQuery(searchValue)
        onClearSaveError?.()
      }}
      selectedBadgeLabel="Searching"
      selectedIdentifier={trimmedQuery || null}
      variant={pickerPaths.length === 1 ? 'selectable' : 'readonly'}
    />
  ) : null

  const validatorPanel = (validatorContext || candidateSuggestions) ? (
    <Box
      data-testid="typeahead-validator-panel"
      sx={{
        maxHeight: 'min(152px, 28vh)',
        overflowY: 'auto',
        pr: 0.25,
      }}
    >
      <Stack spacing={0.75}>
        {validatorContext}
        {candidateSuggestions}
      </Stack>
    </Box>
  ) : null

  const topSlot = (targetSelector || validatorPanel || scopeAndRouteControls) ? (
    <Stack spacing={1}>
      {targetSelector}
      {validatorPanel}
      {scopeAndRouteControls}
    </Stack>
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
      fieldKey={`${objectId}:${selectedPickerPath}:${envelopeRevision}:${effectiveRouteValue}:${scopeChoice ?? 'default'}`}
      fieldLabel={fieldLabel}
      isSaving={isSaving}
      loadError={loadError ?? revisionRefreshError}
      loading={listLoading}
      loadingMessage="Searching…"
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
        const saved = await onSave(effectiveRequestFieldPath, value, searchResult.revision)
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
      scopeSubtitle={scopeLabel ?? 'Live lookup'}
      searchPlaceholder="Search by name, synonym, or ID…"
      showValueTag={false}
      testId="typeahead-option-picker-dialog"
      topSlot={topSlot}
      unsupportedMessage={unsupportedReason}
      warningBanner={currentWarning}
    />
  )
}
