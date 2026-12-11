import { useEffect, useMemo, useRef, useState } from 'react'

import { Button, MenuItem, TextField } from '@mui/material'

import { fetchCurationCVOptions } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationCVOption,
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

function trimmedString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return []
  }
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
}

export function mapCvOptionToPickerItem(option: CurationCVOption): PickerOptionItem {
  const details = option.details ?? {}
  const displayName = trimmedString(details.display_name)
  const abbreviation = trimmedString(details.abbreviation)
  const termName = trimmedString(details.term_name)
  const species = stringList(details.species)
  const explicitDescription = trimmedString(details.description)

  const useDisplayNameAsPrimary = Boolean(displayName && displayName !== option.label)
  const label = useDisplayNameAsPrimary ? displayName! : option.label
  const identifierText = useDisplayNameAsPrimary
    ? option.label
    : abbreviation && abbreviation !== label
      ? abbreviation
      : null

  let description: string | null = explicitDescription
  if (!description && species.length > 0) {
    description = species.length <= 2
      ? species.join(', ')
      : `${species.slice(0, 2).join(', ')} +${species.length - 2}`
  }

  const searchParts = [
    option.label,
    displayName,
    abbreviation,
    termName,
    ...species,
  ].filter((part): part is string => Boolean(part))

  return {
    value: option.candidate_key,
    label,
    identifierText,
    description,
    searchText: searchParts.join(' '),
  }
}

/**
 * Match the currently stored canonical identity against fetched CV options.
 * When a canonical `id` is stored, never fall through to name/label matching
 * if that ID is retired or absent from the current vocabulary.
 */
export function matchCurrentCvCandidateKey(
  resolvedValue: DomainEnvelopeReviewResolvedValue | null,
  options: readonly CurationCVOption[],
): string | null {
  if (!resolvedValue || resolvedValue.resolution_state !== 'resolved' || options.length === 0) {
    return null
  }
  const stored = resolvedValue.stored_identity ?? {}
  const storedId = stored.id
  if (storedId !== null && storedId !== undefined && String(storedId).trim().length > 0) {
    const byId = options.find((opt) => {
      const detailId = opt.details?.internal_id
      return detailId !== null && detailId !== undefined && String(detailId) === String(storedId)
    })
    return byId ? byId.candidate_key : null
  }

  const storedAbbreviation = trimmedString(stored.abbreviation)
  if (storedAbbreviation) {
    const byAbbrev = options.find((opt) => (
      trimmedString(opt.details?.abbreviation) === storedAbbreviation
      || opt.label === storedAbbreviation
    ))
    return byAbbrev ? byAbbrev.candidate_key : null
  }

  const storedName = trimmedString(stored.name)
  if (storedName) {
    const byName = options.find((opt) => (
      trimmedString(opt.details?.term_name) === storedName
      || opt.label === storedName
    ))
    return byName ? byName.candidate_key : null
  }

  const fallbackLabel = trimmedString(resolvedValue.primary_label) ?? trimmedString(resolvedValue.display_text)
  if (fallbackLabel) {
    const byLabel = options.find((opt) => opt.label === fallbackLabel)
    return byLabel ? byLabel.candidate_key : null
  }

  return null
}

export function deriveVocabularySubtitle(options: readonly CurationCVOption[]): string | null {
  const vocabularies = new Set<string>()
  for (const option of options) {
    const vocab = trimmedString(option.details?.vocabulary)
    if (vocab) {
      vocabularies.add(vocab)
    }
  }
  if (vocabularies.size !== 1) {
    return null
  }
  const [vocabulary] = [...vocabularies]
  return `Allowed values · ${vocabulary}`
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
        setRawOptions(response.options)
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

  const pickerItems = useMemo(
    () => rawOptions.map(mapCvOptionToPickerItem),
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

  const currentCandidateKey = useMemo(
    () => matchCurrentCvCandidateKey(activeResolvedValue, rawOptions),
    [activeResolvedValue, rawOptions],
  )

  const scopeSubtitle = useMemo(
    () => (
      loading || loadError
        ? null
        : scopeLabel ?? deriveVocabularySubtitle(rawOptions)
    ),
    [loadError, loading, rawOptions, scopeLabel],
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
      currentValue={currentCandidateKey}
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
