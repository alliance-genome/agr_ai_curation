import { useEffect, useMemo, useRef, useState } from 'react'

import { Button, MenuItem, TextField } from '@mui/material'

import { createCvOptionPresenter } from '@/features/curation/adapters'
import { fetchCurationCVOptions } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationCVOption,
  CurationCVOptionPresentation,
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

export function defaultMapCvOptionToPickerItem(option: CurationCVOption): PickerOptionItem {
  return {
    value: option.candidate_key,
    label: option.label,
    identifierText: null,
    description: null,
    searchText: option.label,
  }
}

export interface CVOptionPickerDialogProps {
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
  /** Adapter-supplied scope key; changes force a fresh CV option lookup. */
  scopeKey?: string | null
  /** Adapter-supplied plain-English scope subtitle shown above the allowed-values list. */
  scopeLabel?: string | null
  recordLabel?: string | null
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

export default function CVOptionPickerDialog({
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
  scopeKey = null,
  scopeLabel = null,
  recordLabel = null,
  isSaving,
  saveError,
  onClearSaveError,
  onRevisionMismatch,
  onClose,
  onRemoveElement,
  onSave,
}: CVOptionPickerDialogProps) {
  const resolvedInitialPath = initialPickerPath && pickerPaths.includes(initialPickerPath)
    ? initialPickerPath
    : pickerPaths[0] ?? fieldPath

  const [selectedPickerPath, setSelectedPickerPath] = useState(resolvedInitialPath)
  const [rawOptions, setRawOptions] = useState<CurationCVOption[]>([])
  const [optionPresentation, setOptionPresentation] = useState<CurationCVOptionPresentation | null>(null)
  const [serverCurrentCandidateKey, setServerCurrentCandidateKey] = useState<string | null>(null)
  const [loadedRevision, setLoadedRevision] = useState<number | null>(null)
  const [loading, setLoading] = useState(() => Boolean(open && resolvedInitialPath))
  const [loadError, setLoadError] = useState<string | null>(null)
  const [retryNonce, setRetryNonce] = useState(0)
  const [confirmingRemovalKey, setConfirmingRemovalKey] = useState<string | null>(null)
  const [revisionRefreshError, setRevisionRefreshError] = useState<string | null>(null)

  const mismatchNotifiedRevisionRef = useRef<number | null>(null)
  const onRevisionMismatchRef = useRef(onRevisionMismatch)
  onRevisionMismatchRef.current = onRevisionMismatch

  useEffect(() => {
    if (!pickerPaths.includes(selectedPickerPath)) {
      setSelectedPickerPath(resolvedInitialPath)
      setConfirmingRemovalKey(null)
    }
  }, [pickerPaths, resolvedInitialPath, selectedPickerPath])

  useEffect(() => {
    if (!open || !selectedPickerPath) {
      return
    }
    const controller = new AbortController()
    let cancelled = false
    setLoading(true)
    setLoadError(null)
    setRevisionRefreshError(null)
    setRawOptions([])
    setOptionPresentation(null)
    setServerCurrentCandidateKey(null)
    setLoadedRevision(null)
    setConfirmingRemovalKey(null)
    mismatchNotifiedRevisionRef.current = null

    void fetchCurationCVOptions(
      {
        sessionId,
        envelopeId,
        objectId,
        fieldPath: selectedPickerPath,
      },
      { signal: controller.signal },
    )
      .then((response) => {
        if (cancelled) {
          return
        }
        const matchedCurrentKey = response.current_candidate_key
          && response.options.some((opt) => opt.candidate_key === response.current_candidate_key)
          ? response.current_candidate_key
          : null
        setRawOptions(response.options)
        setOptionPresentation(response.option_presentation ?? null)
        setServerCurrentCandidateKey(matchedCurrentKey)
        setLoadedRevision(response.envelope_revision)
        setLoading(false)
      })
      .catch((error: unknown) => {
        if (cancelled || (error instanceof DOMException && error.name === 'AbortError')) {
          return
        }
        setLoadError(error instanceof Error ? error.message : 'Unable to load allowed vocabulary values.')
        setLoading(false)
      })

    return () => {
      cancelled = true
      controller.abort()
    }
  }, [envelopeId, envelopeRevision, objectId, open, retryNonce, scopeKey, selectedPickerPath, sessionId])

  const revisionMismatch = loadedRevision !== null && loadedRevision !== envelopeRevision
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

  const optionPresenter = useMemo(
    () => createCvOptionPresenter(optionPresentation),
    [optionPresentation],
  )

  const pickerItems = useMemo(
    () => rawOptions.map((option) => (
      optionPresenter
        ? optionPresenter.presentOption(option)
        : defaultMapCvOptionToPickerItem(option)
    )),
    [optionPresenter, rawOptions],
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

  const scopeSubtitle = useMemo(
    () => (
      loading || loadError
        ? null
        : scopeLabel ?? optionPresenter?.deriveVocabularySubtitle?.(rawOptions) ?? null
    ),
    [loadError, loading, optionPresenter, rawOptions, scopeLabel],
  )

  const targetSelector = pickerPaths.length > 1 ? (
    <TextField
      disabled={isSaving}
      fullWidth
      label="Item to edit"
      onChange={(event) => {
        setSelectedPickerPath(event.target.value)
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
      currentValue={serverCurrentCandidateKey}
      disableSave={revisionMismatch || loadedRevision === null}
      extraFooterAction={removableAction}
      fieldKey={`${objectId}:${selectedPickerPath}:${envelopeRevision}:${loadedRevision ?? 'pending'}:${scopeKey ?? ''}:${retryNonce}`}
      fieldLabel={fieldLabel}
      isSaving={isSaving}
      loadError={loadError ?? revisionRefreshError}
      loading={loading}
      onClose={onClose}
      onRetryLoad={() => {
        onClearSaveError?.()
        setRevisionRefreshError(null)
        mismatchNotifiedRevisionRef.current = null
        setConfirmingRemovalKey(null)
        setRetryNonce((current) => current + 1)
      }}
      onSave={async (value) => {
        if (typeof value !== 'string' || !value || loadedRevision === null || revisionMismatch) {
          return false
        }
        setConfirmingRemovalKey(null)
        const saved = await onSave(selectedPickerPath, value, loadedRevision)
        if (!saved) {
          // Reload fresh options so a same-revision 422 rejection (e.g. retired
          // catalogue candidate) immediately replaces stale options and clears selection.
          setRetryNonce((current) => current + 1)
        }
        return saved
      }}
      open={open}
      options={pickerItems}
      recordLabel={recordLabel}
      saveError={saveError}
      scopeSubtitle={scopeSubtitle}
      showValueTag={false}
      testId="cv-option-picker-dialog"
      topSlot={targetSelector}
    />
  )
}
