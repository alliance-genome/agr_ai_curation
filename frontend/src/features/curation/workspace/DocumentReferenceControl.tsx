import { useCallback, useEffect, useRef, useState } from 'react'
import type { ChangeEvent, FormEvent } from 'react'
import {
  Alert,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from '@mui/material'

import { CurationWorkspaceRequestError } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationDocumentReferenceResult,
  CurationDocumentReferenceSource,
} from '@/features/curation/types'
import {
  ApiHttpError,
  type DocumentSourceProviderMetadata,
} from '@/services/weaviate'
import {
  formatExternalIdsText,
  resolveProviderShortLabelFromMetadata,
} from '@/utils/documentSourcePresentation'

export interface DocumentReferenceTarget {
  title?: string | null
  filename?: string | null
  reference_curie?: string | null
  reference_source?: CurationDocumentReferenceSource | null
  provider_supplement_count?: number | null
}

export interface DocumentReferenceActions {
  find: (identifier: string) => Promise<CurationDocumentReferenceResult>
  link: (identifier: string) => Promise<CurationDocumentReferenceResult>
  unlink: () => Promise<CurationDocumentReferenceResult>
  /** Optional read-only check run when opening the unlink dialog to fetch the latest provider supplement count. */
  refreshProviderSupplementCount?: () => Promise<number | null | undefined>
}

export interface DocumentReferenceControlProps {
  actions: DocumentReferenceActions
  disabled?: boolean
  document: DocumentReferenceTarget
  importEnabled: boolean
  onChanged: () => Promise<void> | void
  onRetrySource?: () => void
  presentation: DocumentSourceProviderMetadata | null
  sourceCheckFailed?: boolean
  variant?: 'inline' | 'header-action'
}

const REFRESH_FAILED_MESSAGE = 'Saved, but the screen did not refresh. Reload this page.'
const CONFLICT_REFRESH_FAILED_MESSAGE =
  'This paper changed elsewhere, and the screen could not refresh. Reload this page.'

function isOutOfDate(error: unknown): boolean {
  if (error instanceof CurationWorkspaceRequestError) {
    return error.status === 409
  }
  if (error instanceof ApiHttpError) {
    return error.httpStatus === 409
  }
  return false
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'The request failed. Try again.'
}

function ComparedPaper({ heading, lines }: { heading: string; lines: Array<string | null | undefined> }) {
  const visibleLines = lines.filter((line): line is string => Boolean(line))
  return (
    <Stack spacing={0.25} sx={{ flex: 1, minWidth: 0 }}>
      <Typography variant="overline" sx={{ color: 'text.secondary', lineHeight: 1.4 }}>
        {heading}
      </Typography>
      {visibleLines.map((line, index) => (
        <Typography key={`${index}-${line}`} variant="body2" sx={{ overflowWrap: 'anywhere' }}>
          {line}
        </Typography>
      ))}
    </Stack>
  )
}

interface LinkDialogProps {
  actions: DocumentReferenceActions
  document: DocumentReferenceTarget
  label: string
  onCancel: () => void
  onLinked: () => void
  onOutOfDate: () => void
  open: boolean
  presentation: DocumentSourceProviderMetadata | null
}

function LinkDialog({
  actions,
  document,
  label,
  onCancel,
  onLinked,
  onOutOfDate,
  open,
  presentation,
}: LinkDialogProps) {
  const [identifier, setIdentifier] = useState('')
  const [found, setFound] = useState<CurationDocumentReferenceResult | null>(null)
  const [foundIdentifier, setFoundIdentifier] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [isBusy, setIsBusy] = useState(false)
  const mountedRef = useRef(true)
  const examples = presentation?.identifierExamples?.join(', ')

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const handleFind = useCallback(async (event: FormEvent) => {
    event.preventDefault()
    const trimmed = identifier.trim()
    if (!trimmed || isBusy) {
      return
    }
    setIsBusy(true)
    setError(null)
    setFound(null)
    try {
      const result = await actions.find(trimmed)
      if (!mountedRef.current) {
        return
      }
      if (result.status === 'found') {
        setFound(result)
        setFoundIdentifier(trimmed)
      } else {
        setError(result.message)
      }
    } catch (findError) {
      if (!mountedRef.current) {
        return
      }
      setError(errorMessage(findError))
      if (isOutOfDate(findError)) {
        onOutOfDate()
      }
    } finally {
      if (mountedRef.current) {
        setIsBusy(false)
      }
    }
  }, [actions, identifier, isBusy, onOutOfDate])

  const handleConfirm = useCallback(async () => {
    setIsBusy(true)
    setError(null)
    try {
      // Save exactly the identifier whose paper the curator is looking at.
      const result = await actions.link(foundIdentifier)
      if (result.status === 'linked') {
        // Always notify the caller after a committed link so caches and other tabs
        // stay synchronized even if this modal unmounted while the PUT was in flight.
        onLinked()
        return
      }
      if (!mountedRef.current) {
        return
      }
      setFound(null)
      setError(result.message)
    } catch (linkError) {
      if (isOutOfDate(linkError)) {
        onOutOfDate()
      }
      if (!mountedRef.current) {
        return
      }
      setFound(null)
      setError(errorMessage(linkError))
    } finally {
      if (mountedRef.current) {
        setIsBusy(false)
      }
    }
  }, [actions, foundIdentifier, onLinked, onOutOfDate])

  return (
    <Dialog fullWidth maxWidth="sm" onClose={isBusy ? undefined : onCancel} open={open}>
      <DialogTitle>Link to {label}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 0.5 }}>
          <DialogContentText variant="body2">
            Enter the paper&apos;s identifier in {label}. You will see the paper it names before
            anything is saved.
          </DialogContentText>
          <Stack component="form" direction="row" onSubmit={handleFind} spacing={1}>
            <TextField
              autoFocus
              disabled={isBusy}
              fullWidth
              helperText={examples ? `For example: ${examples}` : undefined}
              label="Identifier"
              onChange={(event: ChangeEvent<HTMLInputElement>) => {
                setIdentifier(event.target.value)
                setFound(null)
                setError(null)
              }}
              size="small"
              value={identifier}
            />
            <Button
              disabled={isBusy || identifier.trim() === ''}
              sx={{ alignSelf: 'flex-start', height: 40, whiteSpace: 'nowrap', flexShrink: 0 }}
              type="submit"
              variant="outlined"
            >
              Find
            </Button>
          </Stack>
          {error ? <Alert severity="warning">{error}</Alert> : null}
          {found ? (
            <Stack spacing={1.5}>
              <Typography variant="body2">Is this the same paper?</Typography>
              <Stack direction={{ xs: 'column', sm: 'row' }} spacing={2}>
                <ComparedPaper
                  heading="This document"
                  lines={[document.title, document.filename === document.title ? null : document.filename]}
                />
                <ComparedPaper
                  heading={`Found in ${label}`}
                  lines={[
                    found.reference_title,
                    found.reference_curie,
                    formatExternalIdsText(found.external_ids),
                  ]}
                />
              </Stack>
            </Stack>
          ) : null}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button disabled={isBusy} onClick={onCancel} sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}>
          Cancel
        </Button>
        {found ? (
          <Button
            disabled={isBusy}
            onClick={() => void handleConfirm()}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            variant="contained"
          >
            Link this paper
          </Button>
        ) : null}
      </DialogActions>
    </Dialog>
  )
}

function normalizeCount(value: number | null | undefined): number {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : 0
}

export default function DocumentReferenceControl({
  actions,
  disabled = false,
  document,
  importEnabled,
  onChanged,
  onRetrySource,
  presentation,
  sourceCheckFailed = false,
  variant = 'inline',
}: DocumentReferenceControlProps) {
  const [dialog, setDialog] = useState<'link' | 'unlink' | null>(null)
  const [unlinkError, setUnlinkError] = useState<string | null>(null)
  const [isUnlinking, setIsUnlinking] = useState(false)
  const [isCheckingUnlinkSupplements, setIsCheckingUnlinkSupplements] = useState(false)
  const [checkedProviderSupplementCount, setCheckedProviderSupplementCount] = useState<number | null>(null)
  const [unlinkSupplementCheckFailed, setUnlinkSupplementCheckFailed] = useState(false)
  const [unlinkTargetReference, setUnlinkTargetReference] = useState<string | null>(null)
  const [refreshFailureReason, setRefreshFailureReason] = useState<'saved' | 'conflict' | null>(null)
  const mountedRef = useRef(true)
  const unlinkCheckSeqRef = useRef(0)
  const label = presentation?.displayLabel ?? 'the literature source'
  const shortLabel = resolveProviderShortLabelFromMetadata(presentation)
  const reference = document.reference_curie ?? null
  const isImported = document.reference_source === 'imported'
  const propProviderSupplementCount = normalizeCount(document.provider_supplement_count)
  const propCountBaselineRef = useRef(propProviderSupplementCount)
  const providerSupplementCount =
    checkedProviderSupplementCount !== null ? checkedProviderSupplementCount : propProviderSupplementCount
  const canChange = importEnabled && !isImported
  const refreshFailureMessage =
    refreshFailureReason === 'saved'
      ? REFRESH_FAILED_MESSAGE
      : refreshFailureReason === 'conflict'
        ? CONFLICT_REFRESH_FAILED_MESSAGE
        : null

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  // Clear stale modal state if the document's reference state flips (e.g., after a 409 refresh
  // or a relink to a different CURIE while an unlink confirmation is open).
  useEffect(() => {
    if (
      (dialog === 'link' && (Boolean(reference) || isImported))
      || (dialog === 'unlink' && (
        !reference
        || isImported
        || (!isUnlinking && unlinkTargetReference !== null && reference !== unlinkTargetReference)
      ))
    ) {
      unlinkCheckSeqRef.current += 1
      setDialog(null)
      setUnlinkError(null)
      setUnlinkTargetReference(null)
      setIsCheckingUnlinkSupplements(false)
      setCheckedProviderSupplementCount(null)
      setUnlinkSupplementCheckFailed(false)
    }
  }, [dialog, isImported, isUnlinking, reference, unlinkTargetReference])

  // Keep an open unlink confirmation synced if a newer document supplement count arrives from the parent
  // (for example, when a supplement add or removal finishes while the dialog is open), and invalidate
  // any earlier in-flight opening check so a late response cannot overwrite the newer count.
  useEffect(() => {
    if (dialog !== 'unlink') {
      propCountBaselineRef.current = propProviderSupplementCount
      return
    }
    if (propProviderSupplementCount !== propCountBaselineRef.current) {
      propCountBaselineRef.current = propProviderSupplementCount
      unlinkCheckSeqRef.current += 1
      setIsCheckingUnlinkSupplements(false)
      setCheckedProviderSupplementCount(propProviderSupplementCount)
      setUnlinkSupplementCheckFailed(false)
    }
  }, [dialog, propProviderSupplementCount])

  const openUnlinkDialog = useCallback(() => {
    const seq = ++unlinkCheckSeqRef.current
    propCountBaselineRef.current = propProviderSupplementCount
    setUnlinkError(null)
    setUnlinkTargetReference(reference)
    setCheckedProviderSupplementCount(null)
    setUnlinkSupplementCheckFailed(false)
    setDialog('unlink')
    const refreshCount = actions.refreshProviderSupplementCount
    if (!refreshCount) {
      setIsCheckingUnlinkSupplements(false)
      return
    }
    setIsCheckingUnlinkSupplements(true)
    void Promise.resolve(refreshCount())
      .then((freshCount) => {
        if (!mountedRef.current || unlinkCheckSeqRef.current !== seq) {
          return
        }
        if (freshCount === undefined || freshCount === null) {
          setCheckedProviderSupplementCount(null)
          setUnlinkSupplementCheckFailed(true)
        } else {
          setCheckedProviderSupplementCount(normalizeCount(freshCount))
          setUnlinkSupplementCheckFailed(false)
        }
      })
      .catch(() => {
        if (!mountedRef.current || unlinkCheckSeqRef.current !== seq) {
          return
        }
        setUnlinkSupplementCheckFailed(true)
      })
      .finally(() => {
        if (mountedRef.current && unlinkCheckSeqRef.current === seq) {
          setIsCheckingUnlinkSupplements(false)
        }
      })
  }, [actions, propProviderSupplementCount, reference])

  const closeUnlinkDialog = useCallback(() => {
    unlinkCheckSeqRef.current += 1
    setDialog(null)
    setUnlinkTargetReference(null)
    setIsCheckingUnlinkSupplements(false)
    setCheckedProviderSupplementCount(null)
    setUnlinkSupplementCheckFailed(false)
  }, [])

  // Distinguish post-commit refresh failures from rejected 409 conflict refreshes.
  const refreshHeader = useCallback(async (reason: 'saved' | 'conflict') => {
    if (mountedRef.current) {
      setRefreshFailureReason(null)
    }
    try {
      await onChanged()
    } catch {
      if (mountedRef.current) {
        setRefreshFailureReason(reason)
      }
    }
  }, [onChanged])

  const handleLinked = useCallback(() => {
    if (mountedRef.current) {
      setDialog(null)
    }
    void refreshHeader('saved')
  }, [refreshHeader])

  const handleOutOfDate = useCallback(() => {
    void refreshHeader('conflict')
  }, [refreshHeader])

  const handleUnlink = useCallback(async () => {
    setIsUnlinking(true)
    setUnlinkError(null)
    try {
      await actions.unlink()
      if (mountedRef.current) {
        setDialog(null)
      }
      // Always notify caches and other tabs after a committed unlink even if unmounted mid-DELETE.
      void refreshHeader('saved')
    } catch (error) {
      if (isOutOfDate(error)) {
        void refreshHeader('conflict')
      }
      if (!mountedRef.current) {
        return
      }
      setUnlinkError(errorMessage(error))
    } finally {
      if (mountedRef.current) {
        setIsUnlinking(false)
      }
    }
  }, [actions, refreshHeader])

  const dialogs = (
    <>
      {dialog === 'link' && !reference && !isImported ? (
        <LinkDialog
          actions={actions}
          document={document}
          label={label}
          onCancel={() => setDialog(null)}
          onLinked={handleLinked}
          onOutOfDate={handleOutOfDate}
          open
          presentation={presentation}
        />
      ) : null}
      <Dialog
        fullWidth
        maxWidth="xs"
        onClose={isUnlinking ? undefined : closeUnlinkDialog}
        open={dialog === 'unlink' && Boolean(reference) && !isImported}
      >
        <DialogTitle>Unlink this paper?</DialogTitle>
        <DialogContent>
          <Stack spacing={2}>
            <DialogContentText variant="body2">
              This removes the link to {reference}. The curated records stay as they are.
            </DialogContentText>
            {isCheckingUnlinkSupplements ? (
              <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
                <CircularProgress size={14} />
                <Typography variant="body2" color="text.secondary">
                  Checking attached supplemental files...
                </Typography>
              </Stack>
            ) : providerSupplementCount > 0 ? (
              <Alert severity="warning" data-testid="unlink-provider-supplements-warning">
                {providerSupplementCount === 1
                  ? `1 supplemental file from ${label} is attached to this paper. It will stay on this paper after unlinking unless you remove it manually.`
                  : `${providerSupplementCount.toLocaleString('en-US')} supplemental files from ${label} are attached to this paper. They will stay on this paper after unlinking unless you remove them manually.`}
              </Alert>
            ) : unlinkSupplementCheckFailed ? (
              <Alert severity="warning" data-testid="unlink-provider-supplements-warning">
                {`Could not verify whether supplemental files from ${label} are attached. Any attached supplemental files will stay on this paper after unlinking unless you remove them manually.`}
              </Alert>
            ) : null}
            {unlinkError ? <Alert severity="warning">{unlinkError}</Alert> : null}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button
            disabled={isUnlinking}
            onClick={closeUnlinkDialog}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            Cancel
          </Button>
          <Button
            color={providerSupplementCount > 0 || unlinkSupplementCheckFailed ? 'warning' : 'primary'}
            disabled={isUnlinking || isCheckingUnlinkSupplements}
            onClick={() => void handleUnlink()}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            variant="contained"
          >
            Unlink this paper
          </Button>
        </DialogActions>
      </Dialog>
    </>
  )

  if (variant === 'header-action') {
    if (isImported) {
      return (
        <Chip
          color="primary"
          data-testid="document-reference-imported-badge"
          label={shortLabel ? `Imported from ${shortLabel}` : 'Imported from literature source'}
          size="small"
          sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          variant="outlined"
        />
      )
    }

    const canLink = !reference && canChange
    const canUnlink = Boolean(reference) && canChange && document.reference_source === 'curator_link'

    if (!canLink && !canUnlink && !sourceCheckFailed && !refreshFailureMessage) {
      return null
    }

    return (
      <Stack
        data-testid="document-reference"
        direction="row"
        spacing={1}
        sx={{ alignItems: 'center', flexShrink: 0 }}
      >
        {sourceCheckFailed ? (
          <>
            <Typography variant="caption" sx={{ color: 'warning.main' }}>
              Could not check the literature source.
            </Typography>
            <Button
              onClick={onRetrySource}
              size="small"
              sx={{ minWidth: 0, whiteSpace: 'nowrap', flexShrink: 0 }}
            >
              Try again
            </Button>
          </>
        ) : null}
        {refreshFailureMessage ? (
          <Typography variant="caption" sx={{ color: 'warning.main' }}>
            {refreshFailureMessage}
          </Typography>
        ) : null}
        {canLink ? (
          <Button
            disabled={disabled}
            onClick={() => setDialog('link')}
            size="small"
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            variant="outlined"
          >
            {shortLabel ? `Link to ${shortLabel}` : 'Link to literature source'}
          </Button>
        ) : null}
        {canUnlink ? (
          <Button
            disabled={disabled}
            onClick={openUnlinkDialog}
            size="small"
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            variant="outlined"
          >
            Unlink
          </Button>
        ) : null}
        {dialogs}
      </Stack>
    )
  }

  if (!reference && !canChange && !sourceCheckFailed && !refreshFailureMessage) {
    return null
  }

  return (
    <Stack
      data-testid="document-reference"
      direction="row"
      spacing={1}
      sx={{ alignItems: 'center', minHeight: 24 }}
    >
      {reference || canChange ? (
        <Typography variant="caption" sx={{ color: reference ? 'text.secondary' : 'warning.main' }}>
          {reference
            ? `${presentation?.displayLabel ?? 'Reference'}: ${reference}`
            : `Not linked to ${label}`}
        </Typography>
      ) : null}
      {sourceCheckFailed ? (
        <>
          <Typography variant="caption" sx={{ color: 'warning.main' }}>
            Could not check the literature source.
          </Typography>
          <Button
            onClick={onRetrySource}
            size="small"
            sx={{ minWidth: 0, py: 0, fontSize: '0.72rem', whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            Try again
          </Button>
        </>
      ) : null}
      {refreshFailureMessage ? (
        <Typography variant="caption" sx={{ color: 'warning.main' }}>
          {refreshFailureMessage}
        </Typography>
      ) : null}
      {!reference && canChange ? (
        <Button
          aria-label={`Link to ${label}`}
          disabled={disabled}
          onClick={() => setDialog('link')}
          size="small"
          sx={{ minWidth: 0, py: 0, fontSize: '0.72rem', whiteSpace: 'nowrap', flexShrink: 0 }}
        >
          Link
        </Button>
      ) : null}
      {reference && canChange && document.reference_source === 'curator_link' ? (
        <Button
          disabled={disabled}
          onClick={openUnlinkDialog}
          size="small"
          sx={{ minWidth: 0, py: 0, fontSize: '0.72rem', whiteSpace: 'nowrap', flexShrink: 0 }}
        >
          Unlink
        </Button>
      ) : null}
      {dialogs}
    </Stack>
  )
}
