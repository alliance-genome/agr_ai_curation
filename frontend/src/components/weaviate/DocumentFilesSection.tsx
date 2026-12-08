import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
  Paper,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import {
  Download as DownloadIcon,
  UploadFile as UploadFileIcon,
} from '@mui/icons-material'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { publishPaperFilesRefresh, showPaperFilesInViewer } from '@/components/pdfViewer/pdfEvents'
import { normalizePdfViewerDocumentUrl } from '@/components/pdfViewer/viewerDocumentUrl'
import {
  UNNAMED_FILE_LABEL,
  fetchViewerFiles,
  fileDisplayLabel,
  isDownloadableDisplayMode,
  isPdfFile,
  type ViewerFile,
  type ViewerFilesPayload,
} from '@/components/pdfViewer/viewerFiles'
import {
  PDF_JOB_FALLBACK_POLL_INTERVAL_MS,
  PDF_PROGRESS_POLL_INTERVAL_MS,
} from '@/features/documents/documentIntakeConfig'
import {
  PaperSourceFilesContractError,
  fetchPaperSourceFiles,
  type PaperSourceFile,
  type PaperSourceListedFile,
} from '@/features/documents/paperSourceFiles'
import {
  getJobPauseReason,
  hasLeftOutSupplements,
  isActivelyWaitingForSupplementsJob,
  isPausedSupplementWaitJob,
  parseSupplementJobProgress,
  type DocumentFileRemovalCheckResponse,
} from '@/features/documents/supplementProgress'
import {
  autoResumePausedSupplementJobs,
  getPausedSupplementResumeConflictMessage,
  markVisibleTabReturn,
  subscribePausedSupplementResumeEvents,
} from '@/features/documents/pausedSupplementAutoResume'
import {
  AddDocumentSourceFilesError,
  ApiHttpError,
  AuthenticationError,
  DocumentFileRemovalError,
  addDocumentSourceFiles,
  cancelPdfJob,
  checkDocumentFileRemoval,
  dispatchDocumentsListInvalidated,
  fetchActivePdfJobsForDocument,
  fetchDocumentSourceProviderConfiguration,
  fetchPdfJob,
  isActivePdfJobStatus,
  removeDocumentFile,
  type DocumentSourceProvenance,
  type PdfProcessingJob,
  type SupplementUploadResponse,
} from '@/services/weaviate'

import SupplementFilesList from './SupplementFilesList'
import UploadSupplementDialog, { paperUploadOptionsQueryKey } from './UploadSupplementDialog'
import { OmittedSheetsNote } from './OmittedSheetsNote'
import {
  LIBRARY_ADD_TEXT,
  LIBRARY_DOWNLOAD_TEXT,
  LIBRARY_REMOVE_TEXT,
  LISTING_UNREADABLE_TEXT,
  OBSERVATION_TEXT,
  PAUSED_SUPPLEMENT_WAIT_CHIP_LABEL,
  PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT,
  TRY_AGAIN_BUTTON_TEXT,
  addFilesButtonText,
  addFilesRefusalText,
  downloadFileAriaLabel,
  downloadFileFailedText,
  downloadFileUnavailableText,
  duplicateCopiesText,
  fewCharactersNote,
  fileRemovalHttpErrorText,
  fileRemovalRefusalText,
  formatListedFileSize,
  listingRefusalText,
  notShownText,
  paperFileDownloadLabel,
  paperFileDownloadTooltip,
  removeFileAriaLabel,
  removeFileDialogTitle,
  retryLeftOutFilesButtonText,
  sourceFileStatusText,
  uploadedPaperFilesText,
  type FileRemovalErrorDisplay,
} from './paperFileReasonText'

/**
 * The paper's files in its details dialog (ALL-1460 / ALL-1747 / ALL-1749, P10b-ui).
 *
 * The paper's own files come from the viewer's files route. Supplements on papers with
 * another ready file can be removed here after a read-only pre-check and confirmation,
 * refreshing the paper's files, source listing, Library row, and any open viewer tab.
 * For a paper imported from a provider, the provider's other files for it come from the
 * per-paper listing, each with why it is not in the paper (codes worded in
 * `paperFileReasonText.ts`), and converted supplements can be ticked and added here.
 */

/** Query keys, shared with the dialog's "Refresh details". */
export const paperFilesQueryKey = (documentId: string) => ['paper-files', documentId] as const
export const paperSourceFilesQueryKey = (
  documentId: string,
  provider?: string | null,
  referenceKey?: string | null,
) => (
  provider !== undefined || referenceKey !== undefined
    ? (['paper-source-files', documentId, provider ?? null, referenceKey ?? null] as const)
    : (['paper-source-files', documentId] as const)
)
export const paperActiveJobsQueryKey = (documentId: string) => ['paper-active-jobs', documentId] as const
export const documentSourceProviderConfigQueryKey = () =>
  ['document-source-provider-configuration'] as const
export { paperUploadOptionsQueryKey }

/**
 * Reopening the same paper within this time shows the stored listing without asking the
 * provider again (each listing reads the provider and can download up to 20 converted
 * texts). "Refresh details" always asks again.
 */
export const PAPER_SOURCE_FILES_STALE_MS = 5 * 60 * 1000

interface PendingAddJobEntry {
  jobId: string
  recordedAt: number
}

/**
 * Retained in-flight add job ids keyed by document id so closing the dialog mid-add and
 * reopening the same paper within `PAPER_SOURCE_FILES_STALE_MS` reconciles the completed
 * job and busts the 5-minute listing cache.
 */
const pendingAddJobIdsByDocument = new Map<string, PendingAddJobEntry>()
/**
 * Documents whose active-job poll hit 404 and whose follow-up active-jobs lookup failed.
 * Retained across dialog close/reopen within `PAPER_SOURCE_FILES_STALE_MS` so reopening
 * still runs the deferred `/files` + `/source-files` refresh once active jobs settle empty.
 */
const pending404RefreshByDocument = new Map<string, number>()
interface PendingViewerRefreshEntry {
  generation: number
  recordedAt: number
}

interface ActiveViewerRecoveryEntry {
  generation: number
  fetchOrder: number
  promise: Promise<ViewerFilesPayload>
}

/**
 * Per-document direct `/files` refresh sequence, abort controllers, and shared in-flight
 * recovery promises so an older post-mutation refresh finishing late can never overwrite a
 * newer removal, recovery survives dialog close/unmount, and reopening during recovery
 * reuses the same GET.
 */
interface LatestAppliedPaperFilesEntry {
  order: number
  files: ViewerFile[]
}

let nextViewerRefreshGeneration = 0
let paperFilesFetchOrderCounter = 0
const latestViewerRefreshGenerationByDocument = new Map<string, number>()
const latestAppliedPaperFilesFetchOrderByDocument = new Map<string, LatestAppliedPaperFilesEntry>()
const minimumFreshFetchOrderByDocument = new Map<string, number>()
const activeViewerRefreshControllerByDocument = new Map<string, AbortController>()
const activeViewerRecoveryByDocument = new Map<string, ActiveViewerRecoveryEntry>()

/**
 * Documents whose post-removal `/files` fetch failed and still need to publish a
 * `refreshOnlyIfOpen` viewer refresh once a recovery `/files` fetch succeeds.
 * Bounded by `PAPER_SOURCE_FILES_STALE_MS` so inactive documents are never retained indefinitely.
 */
const pendingViewerRefreshByDocument = new Map<string, PendingViewerRefreshEntry>()

function pruneViewerRefreshGenerationIfIdle(documentId: string): void {
  if (
    !activeViewerRefreshControllerByDocument.has(documentId)
    && !activeViewerRecoveryByDocument.has(documentId)
    && !pendingViewerRefreshByDocument.has(documentId)
  ) {
    latestViewerRefreshGenerationByDocument.delete(documentId)
    latestAppliedPaperFilesFetchOrderByDocument.delete(documentId)
    minimumFreshFetchOrderByDocument.delete(documentId)
  }
}

/**
 * Mark an external paper-files refresh signal (e.g. supplement admission) so any older
 * in-flight post-removal recovery GET is bypassed by subsequent `/files` queries.
 */
export function markPaperFilesRefreshSignal(documentId: string): void {
  const order = ++paperFilesFetchOrderCounter
  if (
    activeViewerRefreshControllerByDocument.has(documentId)
    || activeViewerRecoveryByDocument.has(documentId)
  ) {
    minimumFreshFetchOrderByDocument.set(documentId, order)
  }
}

function pruneStalePendingAddJobs(now = Date.now()): void {
  for (const [docId, entry] of pendingAddJobIdsByDocument.entries()) {
    if (now - entry.recordedAt > PAPER_SOURCE_FILES_STALE_MS) {
      pendingAddJobIdsByDocument.delete(docId)
    }
  }
}

function pruneStalePending404Refreshes(now = Date.now()): void {
  for (const [docId, recordedAt] of pending404RefreshByDocument.entries()) {
    if (now - recordedAt > PAPER_SOURCE_FILES_STALE_MS) {
      pending404RefreshByDocument.delete(docId)
    }
  }
}

function pruneStalePendingViewerRefreshes(now = Date.now()): void {
  for (const [docId, entry] of pendingViewerRefreshByDocument.entries()) {
    if (activeViewerRecoveryByDocument.get(docId)?.generation === entry.generation) {
      continue
    }
    if (now - entry.recordedAt > PAPER_SOURCE_FILES_STALE_MS) {
      pendingViewerRefreshByDocument.delete(docId)
      pruneViewerRefreshGenerationIfIdle(docId)
    }
  }
}

function getRetainedAddJobId(documentId: string): string | null {
  pruneStalePendingAddJobs()
  return pendingAddJobIdsByDocument.get(documentId)?.jobId ?? null
}

function hasRetainedAddJobId(documentId: string, jobId: string): boolean {
  return pendingAddJobIdsByDocument.get(documentId)?.jobId === jobId
}

function setRetainedAddJobId(documentId: string, jobId: string): void {
  const now = Date.now()
  pruneStalePendingAddJobs(now)
  pendingAddJobIdsByDocument.set(documentId, { jobId, recordedAt: now })
}

function deleteRetainedAddJobIdIfMatches(documentId: string, jobId: string): void {
  if (pendingAddJobIdsByDocument.get(documentId)?.jobId === jobId) {
    pendingAddJobIdsByDocument.delete(documentId)
  }
}

function hasPending404Refresh(documentId: string): boolean {
  pruneStalePending404Refreshes()
  return pending404RefreshByDocument.has(documentId)
}

function markPending404Refresh(documentId: string): void {
  const now = Date.now()
  pruneStalePending404Refreshes(now)
  pending404RefreshByDocument.set(documentId, now)
}

function clearPending404Refresh(documentId: string): void {
  pending404RefreshByDocument.delete(documentId)
}

function markPendingViewerRefresh(documentId: string, generation: number): void {
  const now = Date.now()
  pruneStalePendingViewerRefreshes(now)
  pendingViewerRefreshByDocument.set(documentId, { generation, recordedAt: now })
}

function clearPendingViewerRefresh(documentId: string): void {
  pendingViewerRefreshByDocument.delete(documentId)
  pruneViewerRefreshGenerationIfIdle(documentId)
}

function consumePendingViewerRefresh(documentId: string, expectedGeneration: number): boolean {
  pruneStalePendingViewerRefreshes()
  const entry = pendingViewerRefreshByDocument.get(documentId)
  if (!entry || entry.generation !== expectedGeneration) {
    return false
  }
  if ((latestViewerRefreshGenerationByDocument.get(documentId) ?? 0) !== expectedGeneration) {
    return false
  }
  pendingViewerRefreshByDocument.delete(documentId)
  pruneViewerRefreshGenerationIfIdle(documentId)
  return true
}

/**
 * Recovery-aware queryFn for `paperFilesQueryKey(documentId)` shared across Library dialogs.
 * Reuses any in-flight unmount-surviving post-removal recovery request and publishes pending
 * `refreshOnlyIfOpen` viewer refreshes so no caller shadows a pending viewer update.
 */
export async function fetchPaperFilesForQuery(
  documentId: string,
  signal?: AbortSignal,
  options?: { bypassInFlightRecovery?: boolean },
): Promise<ViewerFilesPayload> {
  const activeRecovery = activeViewerRecoveryByDocument.get(documentId)
  const minFreshOrder = minimumFreshFetchOrderByDocument.get(documentId) ?? 0
  const latestAppliedOrder = latestAppliedPaperFilesFetchOrderByDocument.get(documentId)?.order ?? 0
  if (
    !options?.bypassInFlightRecovery
    && activeRecovery
    && latestViewerRefreshGenerationByDocument.get(documentId) === activeRecovery.generation
    && activeRecovery.fetchOrder >= minFreshOrder
    && activeRecovery.fetchOrder >= latestAppliedOrder
  ) {
    return await activeRecovery.promise
  }
  const expectedGeneration = latestViewerRefreshGenerationByDocument.get(documentId) ?? 0
  const fetchOrder = ++paperFilesFetchOrderCounter
  const payload = await fetchViewerFiles(documentId, signal)
  if (
    activeViewerRefreshControllerByDocument.has(documentId)
    || activeViewerRecoveryByDocument.has(documentId)
  ) {
    const currentAppliedOrder = latestAppliedPaperFilesFetchOrderByDocument.get(documentId)?.order ?? 0
    if (fetchOrder > currentAppliedOrder) {
      latestAppliedPaperFilesFetchOrderByDocument.set(documentId, {
        order: fetchOrder,
        files: payload.files,
      })
    }
  }
  if (consumePendingViewerRefresh(documentId, expectedGeneration)) {
    showPaperFilesInViewer(documentId, payload.files, { refreshOnlyIfOpen: true })
  }
  return payload
}

/** Whether a document currently has a TTL-bounded pending viewer refresh marker (for tests). */
export function hasPendingViewerRefresh(documentId: string): boolean {
  pruneStalePendingViewerRefreshes()
  return pendingViewerRefreshByDocument.has(documentId)
}

/** Whether a document currently has a tracked viewer refresh generation entry (for tests). */
export function hasTrackedViewerRefreshGeneration(documentId: string): boolean {
  pruneStalePendingViewerRefreshes()
  return latestViewerRefreshGenerationByDocument.has(documentId)
}

/** Clear retained add job ids and deferred refresh markers (used for test isolation). */
export function clearPendingAddJobIds(): void {
  pendingAddJobIdsByDocument.clear()
  pending404RefreshByDocument.clear()
  pendingViewerRefreshByDocument.clear()
  activeViewerRecoveryByDocument.clear()
  latestViewerRefreshGenerationByDocument.clear()
  latestAppliedPaperFilesFetchOrderByDocument.clear()
  minimumFreshFetchOrderByDocument.clear()
  paperFilesFetchOrderCounter = 0
  for (const controller of activeViewerRefreshControllerByDocument.values()) {
    controller.abort()
  }
  activeViewerRefreshControllerByDocument.clear()
}

/**
 * The provider's label for the Files section: only its configured label. The label is
 * required when a provider is registered (the backend refuses to start without one), so
 * a paper whose provider has no label came from a provider this server does not have; the
 * listing would refuse it (`not_imported_from_provider`), so nothing is asked of the
 * provider listing. Never the raw provider id.
 */
export function listedProviderLabel(
  source: Pick<DocumentSourceProvenance, 'provider' | 'providerMetadata'> | null,
): string | null {
  if (!source?.provider) {
    return null
  }
  return source.providerMetadata?.displayLabel ?? null
}

const ROLE_TEXT: Record<ViewerFile['role'], string> = {
  main: 'Main paper',
  supplement: 'Supplement',
}

const EMPTY_FILE_SIZES_BY_ID: ReadonlyMap<string, number> = new Map()

const STATE_TEXT: Record<ViewerFile['status'], string> = {
  ready: 'Ready',
  pending: 'Being added',
  failed: 'Could not be added',
}

function formatObservedDate(value: string): string {
  return new Date(value).toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' })
}

function isAbortError(error: unknown): boolean {
  return (
    typeof error === 'object'
    && error !== null
    && 'name' in error
    && (error as { name?: unknown }).name === 'AbortError'
  )
}

function isSupplementAddJob(job: PdfProcessingJob | null): boolean {
  return job !== null && job.metadata?.job_kind === 'supplement_add'
}

type TickablePaperSourceFile = Extract<PaperSourceFile, { tickable: true }>

function isTickableOtherFile(file: PaperSourceListedFile): file is TickablePaperSourceFile {
  return file.recognized && file.tickable && !file.in_this_paper
}

interface AddRefusalBanner {
  code: string | null
  text: string
  retryable: boolean
}

interface TrackedJobState {
  job: PdfProcessingJob
  origin: 'user_add' | 'server_active'
}

function isAddTrackedJobState(state: TrackedJobState | null): boolean {
  return state !== null && (state.origin === 'user_add' || isSupplementAddJob(state.job))
}

export interface DocumentFilesSectionProps {
  documentId: string
  /** Optional display title/filename for dialog context when uploading supplemental files. */
  documentTitle?: string | null
  /** The provider's display label when the paper is imported from or linked to one; null otherwise. */
  providerLabel: string | null
  /** The provider's short label when configured (e.g. `providerMetadata.shortLabel`); falls back to `providerLabel`. */
  providerShortLabel?: string | null
  /** Optional reference identifier (e.g. CURIE) to reset provider listing state if a paper is re-linked. */
  providerReferenceKey?: string | null
  /** Optional override for the server's configured provider short label on uploaded papers (Card 34). */
  configuredProviderShortLabel?: string | null
  /** The paper's processing status; Library Add fails closed unless explicitly `completed`. */
  processingStatus: string | null
  open: boolean
  /** Called after an active or submitted supplement job finishes so parent document details can refresh. */
  onFilesChanged?: () => void
  /** Optional poll interval override (defaults to env-configured `PDF_PROGRESS_POLL_INTERVAL_MS`). */
  pollIntervalMs?: number
}

function canShowRemoveForFile(file: ViewerFile, allFiles: readonly ViewerFile[]): boolean {
  if (file.role !== 'supplement' || file.status === 'pending') {
    return false
  }
  if (allFiles.length <= 1) {
    return false
  }
  return allFiles.some((other) => other.file_id !== file.file_id && other.status === 'ready')
}

type RemovalDialogState =
  | null
  | {
      file: ViewerFile
      phase: 'checking'
    }
  | {
      file: ViewerFile
      phase: 'check_error'
      text: string
      retryable: boolean
    }
  | {
      file: ViewerFile
      phase: 'refused'
      code: string | null
      text: string
    }
  | {
      file: ViewerFile
      phase: 'confirm'
      check: DocumentFileRemovalCheckResponse
      submitting: boolean
      error: FileRemovalErrorDisplay | null
    }

function basenameOnly(raw: string): string {
  const normalized = raw.replace(/\\/g, '/')
  const segments = normalized.split('/')
  return segments[segments.length - 1]?.trim() ?? ''
}

function parseAttachmentFilename(headerValue: string | null): string | null {
  if (!headerValue) {
    return null
  }
  const utf8Match = /filename\*=UTF-8'[^']*'([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim())
      const base = basenameOnly(decoded)
      if (base.length > 0) {
        return base
      }
    } catch {
      // Fall through to quoted/plain filename= parameter when RFC 5987 decoding fails.
    }
  }
  const quotedMatch = /filename="((?:\\.|[^"\\])+)"/i.exec(headerValue)
  if (quotedMatch?.[1]) {
    const unescaped = quotedMatch[1].replace(/\\(.)/g, '$1')
    const base = basenameOnly(unescaped)
    if (base.length > 0) {
      return base
    }
  }
  const plainMatch = /filename=([^;]+)/i.exec(headerValue)
  if (plainMatch?.[1]) {
    const base = basenameOnly(plainMatch[1].replace(/^["']|["']$/g, ''))
    if (base.length > 0) {
      return base
    }
  }
  return null
}

function fallbackDownloadFilename(file: ViewerFile): string {
  const base = basenameOnly(fileDisplayLabel(file)) || UNNAMED_FILE_LABEL
  if (file.display_mode === 'text') {
    const dotIndex = base.lastIndexOf('.')
    const stem = dotIndex > 0 ? base.slice(0, dotIndex) : base
    return `${stem}.md`
  }
  return base
}

function PaperFileRow({
  file,
  sizeBytes,
  showRemove,
  removeDisabled,
  downloading,
  onDownload,
  onRequestRemove,
}: {
  file: ViewerFile
  sizeBytes: number | null
  showRemove: boolean
  removeDisabled: boolean
  downloading: boolean
  onDownload: (file: ViewerFile) => void
  onRequestRemove: (file: ViewerFile) => void
}) {
  const displayName = fileDisplayLabel(file)
  const formattedSize = formatListedFileSize(sizeBytes)
  const downloadableMode =
    file.status === 'ready'
    && file.download_url !== null
    && isDownloadableDisplayMode(file.display_mode)
      ? file.display_mode
      : null
  const hasActions = downloadableMode !== null || showRemove

  return (
    <Box component="li" sx={{ display: 'flex', alignItems: 'flex-start', gap: 1, py: 0.5 }}>
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            flexWrap: 'wrap',
            columnGap: 1,
            rowGap: 0.5,
            minWidth: 0,
          }}
        >
          <Typography
            variant="body2"
            noWrap
            title={displayName}
            sx={{
              fontWeight: 600,
              minWidth: 0,
              maxWidth: '100%',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {displayName}
          </Typography>
          {formattedSize !== null ? (
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
              sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
            >
              {formattedSize}
            </Typography>
          ) : null}
          <Box sx={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 0.75 }}>
            <Chip size="small" variant="outlined" label={ROLE_TEXT[file.role]} sx={{ flexShrink: 0 }} />
            <Chip size="small" variant="outlined" label={isPdfFile(file) ? 'PDF' : 'Text'} sx={{ flexShrink: 0 }} />
            <Chip
              size="small"
              label={STATE_TEXT[file.status]}
              color={file.status === 'ready' ? 'success' : file.status === 'failed' ? 'error' : 'default'}
              sx={{ flexShrink: 0 }}
            />
          </Box>
        </Box>
        <OmittedSheetsNote summary={file.sheet_summary} />
      </Box>
      {hasActions ? (
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.5,
            flexShrink: 0,
            whiteSpace: 'nowrap',
            ml: 'auto',
          }}
        >
          {downloadableMode !== null ? (
            <Tooltip title={paperFileDownloadTooltip(downloadableMode)}>
              <span>
                <Button
                  size="small"
                  variant="text"
                  disabled={downloading}
                  aria-label={downloadFileAriaLabel(displayName, downloadableMode)}
                  startIcon={
                    downloading
                      ? <CircularProgress size={14} color="inherit" />
                      : <DownloadIcon fontSize="small" />
                  }
                  onClick={() => onDownload(file)}
                  sx={{ minWidth: 'auto', px: 1, whiteSpace: 'nowrap', flexShrink: 0 }}
                >
                  {paperFileDownloadLabel(downloadableMode)}
                </Button>
              </span>
            </Tooltip>
          ) : null}
          {showRemove ? (
            <Button
              size="small"
              color="error"
              variant="text"
              disabled={removeDisabled}
              aria-label={removeFileAriaLabel(displayName)}
              onClick={() => onRequestRemove(file)}
              sx={{ minWidth: 'auto', px: 1, whiteSpace: 'nowrap', flexShrink: 0 }}
            >
              {LIBRARY_REMOVE_TEXT.buttonLabel}
            </Button>
          ) : null}
        </Box>
      ) : null}
    </Box>
  )
}

function FileRemovalDialog({
  state,
  actionDisabled,
  onClose,
  onRetryPrecheck,
  onConfirm,
}: {
  state: RemovalDialogState
  actionDisabled: boolean
  onClose: () => void
  onRetryPrecheck: () => void
  onConfirm: () => void
}) {
  const displayName = state ? fileDisplayLabel(state.file) : ''
  const isSubmittingDelete = state?.phase === 'confirm' && state.submitting

  return (
    <Dialog
      open={state !== null}
      onClose={isSubmittingDelete ? undefined : onClose}
      aria-labelledby="remove-paper-file-dialog-title"
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle id="remove-paper-file-dialog-title">
        {state ? removeFileDialogTitle(displayName) : ''}
      </DialogTitle>
      <DialogContent>
        {state?.phase === 'checking' ? (
          <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', py: 1 }}>
            <CircularProgress size={16} />
            <Typography variant="body2">Checking whether this file can be removed...</Typography>
          </Stack>
        ) : state?.phase === 'check_error' ? (
          <Alert severity="warning">{state.text}</Alert>
        ) : state?.phase === 'refused' ? (
          <Alert severity="warning">{state.text}</Alert>
        ) : state?.phase === 'confirm' ? (
          <Stack spacing={1.5} sx={{ pt: 0.5 }}>
            <Typography variant="body2">{LIBRARY_REMOVE_TEXT.confirmBody}</Typography>
            {state.check.review_and_curate_would_refuse ? (
              <Alert severity="warning">{LIBRARY_REMOVE_TEXT.newestResultQuotesFileWarning}</Alert>
            ) : null}
            {state.error ? (
              <Alert severity="warning">{state.error.text}</Alert>
            ) : null}
          </Stack>
        ) : null}
      </DialogContent>
      <DialogActions>
        {state?.phase === 'checking' ? (
          <Button onClick={onClose}>{LIBRARY_REMOVE_TEXT.cancelButton}</Button>
        ) : state?.phase === 'check_error' ? (
          <>
            <Button onClick={onClose}>Close</Button>
            {state.retryable ? (
              <Button variant="contained" disabled={actionDisabled} onClick={onRetryPrecheck}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            ) : null}
          </>
        ) : state?.phase === 'refused' ? (
          <Button onClick={onClose}>Close</Button>
        ) : state?.phase === 'confirm' ? (
          <>
            <Button onClick={onClose} disabled={state.submitting}>
              {LIBRARY_REMOVE_TEXT.cancelButton}
            </Button>
            <Button
              variant="contained"
              color="error"
              disabled={state.submitting || actionDisabled}
              onClick={onConfirm}
              startIcon={state.submitting ? <CircularProgress size={14} color="inherit" /> : undefined}
            >
              {state.submitting
                ? 'Removing...'
                : state.error?.retryable
                  ? TRY_AGAIN_BUTTON_TEXT
                  : LIBRARY_REMOVE_TEXT.confirmButton}
            </Button>
          </>
        ) : null}
      </DialogActions>
    </Dialog>
  )
}

function SourceFileRow({
  file,
  provider,
  canSelect,
  selected,
  selectionDisabled,
  onToggleSelect,
}: {
  file: PaperSourceListedFile
  provider: string
  canSelect: boolean
  selected: boolean
  selectionDisabled: boolean
  onToggleSelect: (providerFileId: string) => void
}) {
  const fileName = file.display_name || UNNAMED_FILE_LABEL
  const formattedSize = formatListedFileSize(file.size_bytes)
  const observation = file.recognized ? file.last_provider_observation : null
  const fewCharacters = file.recognized ? file.check.few_characters_count : null
  const omittedSheetSummary = file.recognized && file.check.status === 'passed'
    ? file.check.sheet_summary
    : null
  return (
    <Box component="li" sx={{ py: 0.5 }}>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
        {canSelect ? (
          <Checkbox
            size="small"
            checked={selected}
            disabled={selectionDisabled}
            onChange={() => onToggleSelect(file.provider_file_id)}
            slotProps={{ input: { 'aria-label': fileName } }}
            sx={{ p: 0.25 }}
          />
        ) : null}
        <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
          {fileName}
        </Typography>
        {formattedSize !== null ? (
          <Typography
            component="span"
            variant="caption"
            color="text.secondary"
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            {formattedSize}
          </Typography>
        ) : null}
        {file.recognized && file.file_role === 'main' ? (
          <Chip size="small" variant="outlined" label={ROLE_TEXT.main} />
        ) : null}
      </Box>
      <Typography variant="body2" color="text.secondary">{sourceFileStatusText(file, provider)}</Typography>
      {fewCharacters !== null ? (
        <Typography variant="body2" color="text.secondary">{fewCharactersNote(fewCharacters)}</Typography>
      ) : null}
      <OmittedSheetsNote summary={omittedSheetSummary} />
      {observation ? (
        <Typography variant="body2" color="text.secondary">
          {OBSERVATION_TEXT[observation.code](provider, formatObservedDate(observation.observed_at))}
        </Typography>
      ) : null}
    </Box>
  )
}

function NonProviderActiveJobsPart({
  documentId,
  open,
  pollIntervalMs,
  onBusyChange,
  onActiveJobChange,
}: {
  documentId: string
  open: boolean
  pollIntervalMs: number
  onBusyChange: (busy: boolean) => void
  onActiveJobChange: (targetDocumentId: string, job: PdfProcessingJob | null) => void
}) {
  const activeJobsQuery = useQuery({
    queryKey: paperActiveJobsQueryKey(documentId),
    queryFn: ({ signal }) => fetchActivePdfJobsForDocument(documentId, { signal }),
    enabled: open,
    retry: false,
    refetchOnWindowFocus: false,
    refetchInterval: (query) => {
      if (!open) {
        return false
      }
      const jobs = query.state.data
      const active =
        query.state.status === 'success' && Array.isArray(jobs)
          ? (jobs.find((job) => isActivePdfJobStatus(job.status)) ?? null)
          : null
      // Supplement-add jobs are polled directly by UploadedSupplementJobTracker;
      // paused jobs have no running worker to poll. Keep fallback polling for
      // non-supplement, non-paused import jobs only.
      return active !== null && !isSupplementAddJob(active) && active.status !== 'paused'
        ? pollIntervalMs
        : false
    },
  })

  const activeJob = useMemo(
    () => (
      activeJobsQuery.isError
        ? null
        : (activeJobsQuery.data?.find((job) => isActivePdfJobStatus(job.status)) ?? null)
    ),
    [activeJobsQuery.data, activeJobsQuery.isError],
  )

  const activeJobsSettled =
    activeJobsQuery.isSuccess && activeJobsQuery.fetchStatus === 'idle'
  const busy = !open || !activeJobsSettled || activeJob !== null

  useEffect(() => {
    onBusyChange(busy)
  }, [busy, onBusyChange])

  useEffect(() => {
    onActiveJobChange(documentId, open ? activeJob : null)
  }, [activeJob, documentId, onActiveJobChange, open])

  useEffect(() => () => {
    onBusyChange(true)
    onActiveJobChange(documentId, null)
  }, [documentId, onActiveJobChange, onBusyChange])

  if (activeJob !== null && !isSupplementAddJob(activeJob)) {
    if (activeJob.status === 'paused') {
      return <Alert severity="warning">{PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT}</Alert>
    }
    return <Alert severity="info">{LIBRARY_ADD_TEXT.importStillRunning}</Alert>
  }
  if (activeJobsQuery.isError) {
    return (
      <Alert
        severity="warning"
        action={(
          <Button size="small" color="inherit" onClick={() => void activeJobsQuery.refetch()}>
            {TRY_AGAIN_BUTTON_TEXT}
          </Button>
        )}
      >
        Could not check whether this paper has an active import.
      </Alert>
    )
  }
  return null
}

function UploadedPaperFilesNotice({
  configuredProviderShortLabel,
  open,
}: {
  configuredProviderShortLabel?: string | null
  open: boolean
}) {
  const providerConfigQuery = useQuery({
    queryKey: documentSourceProviderConfigQueryKey(),
    queryFn: ({ signal }) => fetchDocumentSourceProviderConfiguration({ signal }),
    enabled: open && configuredProviderShortLabel === undefined,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: PAPER_SOURCE_FILES_STALE_MS,
  })

  if (configuredProviderShortLabel !== undefined) {
    return configuredProviderShortLabel ? (
      <Typography variant="body2" color="text.secondary">
        {uploadedPaperFilesText(configuredProviderShortLabel)}
      </Typography>
    ) : null
  }

  if (!providerConfigQuery.data?.importEnabled) {
    return null
  }
  const shortLabel =
    providerConfigQuery.data.presentation?.shortLabel
    ?? providerConfigQuery.data.presentation?.displayLabel
  if (!shortLabel) {
    return null
  }
  return (
    <Typography variant="body2" color="text.secondary">
      {uploadedPaperFilesText(shortLabel)}
    </Typography>
  )
}

function UploadedSupplementJobTracker({
  documentId,
  open,
  acceptedUploadJob,
  providerShortLabel,
  pollIntervalMs,
  onBusyChange,
  onTrackedJobChange,
  refreshPaperSurfaces,
  onFilesChanged,
  removalResetSeq,
}: {
  documentId: string
  open: boolean
  acceptedUploadJob: PdfProcessingJob | null
  providerShortLabel?: string | null
  pollIntervalMs: number
  onBusyChange: (busy: boolean) => void
  onTrackedJobChange?: (job: PdfProcessingJob | null) => void
  refreshPaperSurfaces: (
    targetDocumentId: string,
    options?: { invalidateFilesOnFailure?: boolean },
  ) => Promise<void>
  onFilesChanged?: () => void
  removalResetSeq: number
}) {
  const queryClient = useQueryClient()
  const [trackedJob, setTrackedJob] = useState<PdfProcessingJob | null>(acceptedUploadJob)
  const [pollError, setPollError] = useState<string | null>(null)
  const [pollRetryCount, setPollRetryCount] = useState(0)
  const [cancellingJob, setCancellingJob] = useState(false)
  const [cancelError, setCancelError] = useState<string | null>(null)
  const [resumeConflictMessage, setResumeConflictMessage] = useState<string | null>(null)
  const [reconcilingRetainedJob, setReconcilingRetainedJob] = useState(
    () => open && acceptedUploadJob === null && getRetainedAddJobId(documentId) !== null,
  )
  const [refreshingAfterFinish, setRefreshingAfterFinish] = useState(false)

  const mountedRef = useRef(true)
  const activeDocumentIdRef = useRef(documentId)
  activeDocumentIdRef.current = documentId
  const onFilesChangedRef = useRef(onFilesChanged)
  onFilesChangedRef.current = onFilesChanged
  const onTrackedJobChangeRef = useRef(onTrackedJobChange)
  onTrackedJobChangeRef.current = onTrackedJobChange
  const lastRemovalResetSeqRef = useRef(removalResetSeq)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  useEffect(() => {
    if (lastRemovalResetSeqRef.current === removalResetSeq) {
      return
    }
    lastRemovalResetSeqRef.current = removalResetSeq
    setTrackedJob((current) => {
      if (current && current.status === 'completed') {
        onTrackedJobChangeRef.current?.(null)
        return null
      }
      return current
    })
  }, [removalResetSeq])

  const finishJob = useCallback(async (targetDocumentId: string) => {
    if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
      setRefreshingAfterFinish(true)
    }
    try {
      await refreshPaperSurfaces(targetDocumentId, { invalidateFilesOnFailure: true })
      await queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] })
    } finally {
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setRefreshingAfterFinish(false)
        setReconcilingRetainedJob(false)
        setPollError(null)
        dispatchDocumentsListInvalidated(onFilesChangedRef.current)
      } else {
        dispatchDocumentsListInvalidated()
      }
    }
  }, [queryClient, refreshPaperSurfaces])

  const finishJobRef = useRef(finishJob)
  finishJobRef.current = finishJob

  useEffect(() => {
    if (!open || !acceptedUploadJob || acceptedUploadJob.document_id !== documentId) {
      return
    }
    setPollError(null)
    setReconcilingRetainedJob(false)
    setTrackedJob(acceptedUploadJob)
    if (!isActivePdfJobStatus(acceptedUploadJob.status)) {
      deleteRetainedAddJobIdIfMatches(documentId, acceptedUploadJob.job_id)
      void finishJobRef.current(documentId)
    }
  }, [acceptedUploadJob, documentId, open])

  // Reconcile a retained manual-upload job if the dialog was closed mid-job and reopened.
  useEffect(() => {
    if (!open || acceptedUploadJob !== null) {
      setReconcilingRetainedJob(false)
      return
    }
    const retainedJobId = getRetainedAddJobId(documentId)
    if (!retainedJobId) {
      setReconcilingRetainedJob(false)
      return
    }
    let cancelled = false
    const controller = new AbortController()
    const targetDocumentId = documentId
    setReconcilingRetainedJob(true)

    void (async () => {
      try {
        const latest = await fetchPdfJob(retainedJobId, { signal: controller.signal })
        if (
          cancelled
          || controller.signal.aborted
          || !hasRetainedAddJobId(targetDocumentId, retainedJobId)
        ) {
          return
        }
        if (latest.document_id !== targetDocumentId) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          return
        }
        setPollError(null)
        setTrackedJob(latest)
        onTrackedJobChangeRef.current?.(latest)
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          await finishJobRef.current(targetDocumentId)
        }
      } catch (error) {
        if (
          cancelled
          || controller.signal.aborted
          || isAbortError(error)
          || !hasRetainedAddJobId(targetDocumentId, retainedJobId)
        ) {
          return
        }
        if (error instanceof ApiHttpError && error.httpStatus === 404) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          onTrackedJobChangeRef.current?.(null)
          await finishJobRef.current(targetDocumentId)
        } else {
          setPollError('Could not check progress for adding files.')
        }
      } finally {
        if (!cancelled && !controller.signal.aborted) {
          setReconcilingRetainedJob(false)
        }
      }
    })()

    return () => {
      cancelled = true
      controller.abort()
    }
  }, [acceptedUploadJob, documentId, open, pollRetryCount])

  const trackedJobRef = useRef<PdfProcessingJob | null>(trackedJob)
  trackedJobRef.current = trackedJob

  const trackedJobId = trackedJob?.job_id ?? null
  const isTrackedJobActive = trackedJob !== null && isActivePdfJobStatus(trackedJob.status)
  const isTrackedJobPaused = trackedJob !== null && trackedJob.status === 'paused'
  const isTrackedJobPausedSupplementWait = trackedJob !== null && isPausedSupplementWaitJob(trackedJob)
  const trackedJobUpdatedAt = trackedJob?.updated_at ?? null
  const trackedJobKind = typeof trackedJob?.metadata?.job_kind === 'string' ? trackedJob.metadata.job_kind : null
  const trackedJobPauseReason = trackedJob ? getJobPauseReason(trackedJob) : null

  useEffect(() => {
    setCancellingJob(false)
    setCancelError(null)
    setResumeConflictMessage(null)
  }, [documentId, open, trackedJobId])

  useEffect(() => {
    if (!open || !trackedJobId || !isTrackedJobPausedSupplementWait) {
      return
    }
    const targetDocumentId = documentId
    const targetJobId = trackedJobId
    const controller = new AbortController()

    const applyResumed = (resumedJob: PdfProcessingJob) => {
      if (
        controller.signal.aborted
        || !mountedRef.current
        || activeDocumentIdRef.current !== targetDocumentId
        || resumedJob.job_id !== targetJobId
      ) {
        return
      }
      setTrackedJob(resumedJob)
      onTrackedJobChangeRef.current?.(resumedJob)
      setCancelError(null)
      setResumeConflictMessage(null)
      setPollError(null)
    }

    const reconcileConflict = async (conflictMessage?: string) => {
      try {
        const latest = await fetchPdfJob(targetJobId, { signal: controller.signal })
        if (
          controller.signal.aborted
          || !mountedRef.current
          || activeDocumentIdRef.current !== targetDocumentId
          || latest.document_id !== targetDocumentId
        ) {
          return
        }
        setTrackedJob(latest)
        onTrackedJobChangeRef.current?.(latest)
        if (latest.status === 'paused' && conflictMessage?.trim()) {
          setResumeConflictMessage(conflictMessage.trim())
        } else {
          setResumeConflictMessage(null)
        }
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, targetJobId)
          await finishJobRef.current(targetDocumentId)
        }
      } catch {
        if (!controller.signal.aborted && mountedRef.current && conflictMessage?.trim()) {
          setResumeConflictMessage(conflictMessage.trim())
        }
      }
    }

    const runAutoResume = () => {
      const currentJob = trackedJobRef.current
      if (!currentJob || currentJob.job_id !== targetJobId || !isPausedSupplementWaitJob(currentJob)) {
        return
      }
      autoResumePausedSupplementJobs([currentJob], {
        signal: controller.signal,
      })
    }

    const unsubscribe = subscribePausedSupplementResumeEvents((event) => {
      if (event.type === 'resumed' && event.job.job_id === targetJobId) {
        applyResumed(event.job)
      } else if (event.type === 'conflict' && event.jobId === targetJobId) {
        void reconcileConflict(event.message)
      }
    })

    const handleVisibleReturn = () => {
      if (document.visibilityState === 'hidden') {
        return
      }
      markVisibleTabReturn()
      runAutoResume()
    }

    runAutoResume()
    document.addEventListener('visibilitychange', handleVisibleReturn)
    window.addEventListener('focus', handleVisibleReturn)
    return () => {
      controller.abort()
      unsubscribe()
      document.removeEventListener('visibilitychange', handleVisibleReturn)
      window.removeEventListener('focus', handleVisibleReturn)
    }
  }, [
    documentId,
    isTrackedJobPausedSupplementWait,
    open,
    trackedJobId,
    trackedJobKind,
    trackedJobPauseReason,
    trackedJobUpdatedAt,
  ])

  const effectivePollDelayMs = isTrackedJobPaused
    ? Math.max(pollIntervalMs, PDF_JOB_FALLBACK_POLL_INTERVAL_MS)
    : pollIntervalMs

  useEffect(() => {
    if (!open || !trackedJobId || !isTrackedJobActive) {
      return
    }
    let cancelled = false
    let timerId: number | null = null
    const controller = new AbortController()
    const polledDocumentId = documentId

    const pollOnce = async () => {
      if (isTrackedJobPaused && document.visibilityState === 'hidden') {
        if (!cancelled) {
          timerId = window.setTimeout(() => {
            void pollOnce()
          }, effectivePollDelayMs)
        }
        return
      }
      try {
        const latest = await fetchPdfJob(trackedJobId, { signal: controller.signal })
        if (cancelled || controller.signal.aborted) {
          return
        }
        if (latest.document_id !== polledDocumentId) {
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          return
        }
        setTrackedJob(latest)
        onTrackedJobChangeRef.current?.(latest)
        if (latest.status !== 'paused') {
          setResumeConflictMessage(null)
        }
        setPollError(null)
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          await finishJobRef.current(polledDocumentId)
          return
        }
      } catch (error) {
        if (cancelled || controller.signal.aborted || isAbortError(error)) {
          return
        }
        if (error instanceof ApiHttpError && error.httpStatus === 404) {
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          setTrackedJob(null)
          onTrackedJobChangeRef.current?.(null)
          setPollError(null)
          await finishJobRef.current(polledDocumentId)
          return
        }
        setPollError('Could not check progress for adding files.')
        return
      }
      if (!cancelled) {
        timerId = window.setTimeout(() => {
          void pollOnce()
        }, effectivePollDelayMs)
      }
    }

    timerId = window.setTimeout(() => {
      void pollOnce()
    }, effectivePollDelayMs)

    return () => {
      cancelled = true
      controller.abort()
      if (timerId !== null) {
        window.clearTimeout(timerId)
      }
    }
  }, [documentId, effectivePollDelayMs, isTrackedJobActive, isTrackedJobPaused, open, pollRetryCount, trackedJobId])

  const handleCancelTrackedJob = useCallback(async () => {
    if (!trackedJob || cancellingJob) {
      return
    }
    const targetDocumentId = documentId
    const targetJobId = trackedJob.job_id
    setCancellingJob(true)
    setCancelError(null)
    try {
      const response = await cancelPdfJob(targetJobId)
      if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
        return
      }
      setTrackedJob(response.job)
      onTrackedJobChangeRef.current?.(response.job)
      setPollError(null)
      await queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] })
      if (!isActivePdfJobStatus(response.job.status)) {
        deleteRetainedAddJobIdIfMatches(targetDocumentId, targetJobId)
        await finishJobRef.current(targetDocumentId)
      }
    } catch (error) {
      if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
        return
      }
      setCancelError(error instanceof Error ? error.message : 'Could not cancel this job.')
    } finally {
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setCancellingJob(false)
      }
    }
  }, [cancellingJob, documentId, queryClient, trackedJob])

  const busy = isTrackedJobActive || cancellingJob || reconcilingRetainedJob || refreshingAfterFinish
  useEffect(() => {
    onBusyChange(busy)
  }, [busy, onBusyChange])

  useEffect(() => () => {
    onBusyChange(false)
  }, [onBusyChange])

  if (!trackedJob && !pollError) {
    return null
  }

  const rawTrackedProgress = trackedJob
    ? parseSupplementJobProgress(trackedJob.metadata, { currentStage: trackedJob.current_stage })
    : null
  const trackedProgress = rawTrackedProgress
    ? (isActivelyWaitingForSupplementsJob(trackedJob)
      ? rawTrackedProgress
      : { ...rawTrackedProgress, supplement_wait_ends_at: null })
    : null
  const terminalAlertText =
    trackedJob && !isTrackedJobActive && (trackedJob.status === 'failed' || trackedJob.status === 'cancelled')
      ? trackedJob.error_message || trackedJob.message || (trackedJob.status === 'cancelled' ? 'Cancelled' : 'Adding files failed.')
      : null

  return (
    <Stack spacing={1} aria-live="polite">
      {trackedJob ? (
        <>
          <Typography variant="subtitle2">
            {LIBRARY_ADD_TEXT.addingFilesHeading}
          </Typography>
          {isTrackedJobPaused ? (
            <Alert
              severity="warning"
              action={(
                <Button
                  size="small"
                  color="error"
                  variant="outlined"
                  disabled={cancellingJob}
                  onClick={() => void handleCancelTrackedJob()}
                >
                  {cancellingJob ? 'Cancelling...' : 'Cancel'}
                </Button>
              )}
            >
              <Stack direction="row" spacing={1} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
                <Chip size="small" label={PAUSED_SUPPLEMENT_WAIT_CHIP_LABEL} color="warning" />
                <Typography variant="body2">
                  {resumeConflictMessage
                    || getPausedSupplementResumeConflictMessage(trackedJob)
                    || PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT}
                </Typography>
              </Stack>
            </Alert>
          ) : isTrackedJobActive ? (
            <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
              <CircularProgress size={14} />
              <Typography variant="body2" color="text.secondary">
                {trackedJob.message || 'Adding files...'}
              </Typography>
            </Stack>
          ) : terminalAlertText ? (
            <Alert severity={trackedJob.status === 'failed' ? 'warning' : 'info'}>
              {terminalAlertText}
            </Alert>
          ) : trackedJob.message ? (
            <Typography variant="body2" color="text.secondary">
              {trackedJob.message}
            </Typography>
          ) : null}
          {cancelError ? (
            <Alert severity="error" onClose={() => setCancelError(null)}>
              {cancelError}
            </Alert>
          ) : null}
          <SupplementFilesList
            progress={trackedProgress}
            currentStage={trackedJob.current_stage}
            providerShortLabel={providerShortLabel}
          />
        </>
      ) : null}
      {pollError ? (
        <Alert
          severity="warning"
          action={(
            <Button
              size="small"
              color="inherit"
              onClick={() => {
                setPollError(null)
                setPollRetryCount((count) => count + 1)
              }}
            >
              {TRY_AGAIN_BUTTON_TEXT}
            </Button>
          )}
        >
          {pollError}
        </Alert>
      ) : null}
    </Stack>
  )
}

function ProviderFilesPart({
  documentId,
  provider,
  providerShortLabel,
  providerReferenceKey,
  processingStatus,
  open,
  onFilesChanged,
  pollIntervalMs,
  isRemovalBusy,
  onAddBusyChange,
  onUploadBlockedChange,
  onSourceFileSizesChange,
  acceptedUploadJob,
  refreshPaperSurfaces,
  removalResetSeq,
}: {
  documentId: string
  provider: string
  providerShortLabel?: string | null
  providerReferenceKey?: string | null
  processingStatus: string | null
  open: boolean
  onFilesChanged?: () => void
  pollIntervalMs: number
  isRemovalBusy: boolean
  onAddBusyChange: (busy: boolean) => void
  onUploadBlockedChange: (blocked: boolean) => void
  onSourceFileSizesChange: (targetDocumentId: string, sizesByFileId: ReadonlyMap<string, number>) => void
  acceptedUploadJob: PdfProcessingJob | null
  refreshPaperSurfaces: (
    targetDocumentId: string,
    options?: { invalidateFilesOnFailure?: boolean },
  ) => Promise<void>
  removalResetSeq: number
}) {
  const queryClient = useQueryClient()
  const shortProvider = providerShortLabel?.trim() || provider
  const isPaperCompleted = processingStatus?.toLowerCase() === 'completed'

  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set())
  const [submitting, setSubmitting] = useState(false)
  const [cancellingJob, setCancellingJob] = useState(false)
  const [cancelError, setCancelError] = useState<string | null>(null)
  const [resumeConflictMessage, setResumeConflictMessage] = useState<string | null>(null)
  const [addRefusal, setAddRefusal] = useState<AddRefusalBanner | null>(null)
  const [importDisabled, setImportDisabled] = useState(false)
  const [trackedJobState, setTrackedJobState] = useState<TrackedJobState | null>(null)
  const [reconcilingRetainedJob, setReconcilingRetainedJob] = useState(
    () => open && getRetainedAddJobId(documentId) !== null,
  )
  const [retainedReconcileFailed, setRetainedReconcileFailed] = useState(false)
  const [retainedRetryCount, setRetainedRetryCount] = useState(0)
  const [pending404Refresh, setPending404Refresh] = useState(
    () => open && hasPending404Refresh(documentId),
  )
  const [refreshingAfterAdd, setRefreshingAfterAdd] = useState(false)
  const [pollError, setPollError] = useState<string | null>(null)
  const [pollRetryCount, setPollRetryCount] = useState(0)

  const mountedRef = useRef(true)
  const activeDocumentIdRef = useRef(documentId)
  activeDocumentIdRef.current = documentId
  const onFilesChangedRef = useRef(onFilesChanged)
  onFilesChangedRef.current = onFilesChanged
  const submitAbortControllerRef = useRef<AbortController | null>(null)
  const lastRemovalResetSeqRef = useRef(removalResetSeq)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      submitAbortControllerRef.current?.abort()
      submitAbortControllerRef.current = null
    }
  }, [])

  // Reset transient selection, progress, and refusal state when switching papers or closing the dialog.
  useEffect(() => {
    submitAbortControllerRef.current?.abort()
    submitAbortControllerRef.current = null
    setSelectedIds(new Set())
    setSubmitting(false)
    setCancellingJob(false)
    setCancelError(null)
    setResumeConflictMessage(null)
    setAddRefusal(null)
    setImportDisabled(false)
    setTrackedJobState(null)
    setRetainedReconcileFailed(false)
    setPending404Refresh(open && hasPending404Refresh(documentId))
    setRefreshingAfterAdd(false)
    setPollError(null)
    setPollRetryCount(0)
  }, [documentId, open])

  // Clear a stale completed "Adding files" summary after a subsequent file removal refreshes
  // this paper, preserving active jobs, failed/cancelled add alerts, and server-discovered
  // supplement-wait outcomes, and never falsely clearing on mount/paper switch.
  useEffect(() => {
    if (lastRemovalResetSeqRef.current === removalResetSeq) {
      return
    }
    lastRemovalResetSeqRef.current = removalResetSeq
    setTrackedJobState((current) => {
      if (current === null || current.job.status !== 'completed' || !isAddTrackedJobState(current)) {
        return current
      }
      return null
    })
  }, [removalResetSeq])

  const listingQuery = useQuery({
    queryKey: paperSourceFilesQueryKey(documentId, provider, providerReferenceKey),
    queryFn: ({ signal }) => fetchPaperSourceFiles(documentId, signal),
    enabled: open,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: PAPER_SOURCE_FILES_STALE_MS,
  })

  const activeJobsQuery = useQuery({
    queryKey: paperActiveJobsQueryKey(documentId),
    queryFn: ({ signal }) => fetchActivePdfJobsForDocument(documentId, { signal }),
    enabled: open,
    retry: false,
    refetchOnWindowFocus: false,
  })

  const refetchActiveJobsRef = useRef(activeJobsQuery.refetch)
  refetchActiveJobsRef.current = activeJobsQuery.refetch

  const serverActiveJob = useMemo(
    () => (
      activeJobsQuery.isError
        ? null
        : (activeJobsQuery.data?.find((job) => isActivePdfJobStatus(job.status)) ?? null)
    ),
    [activeJobsQuery.data, activeJobsQuery.isError],
  )

  const handleTrackedJobFinished = useCallback(async (targetDocumentId: string) => {
    clearPending404Refresh(targetDocumentId)
    if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
      setPending404Refresh(false)
      setRefreshingAfterAdd(true)
    }

    try {
      await refreshPaperSurfaces(targetDocumentId)
    } finally {
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setRefreshingAfterAdd(false)
        setReconcilingRetainedJob(false)
        setRetainedReconcileFailed(false)
        setPollError(null)
        setAddRefusal((prev) => (prev?.code === 'import_in_progress' ? null : prev))
        dispatchDocumentsListInvalidated(onFilesChangedRef.current)
      } else {
        dispatchDocumentsListInvalidated()
      }
    }
  }, [refreshPaperSurfaces])

  const handleTrackedJobFinishedRef = useRef(handleTrackedJobFinished)
  handleTrackedJobFinishedRef.current = handleTrackedJobFinished

  // Reconcile a retained add job started before the dialog closed so reopening within the
  // 5-minute listing cache window never re-offers files that already finished adding.
  useEffect(() => {
    if (!open) {
      setReconcilingRetainedJob(false)
      setRetainedReconcileFailed(false)
      return
    }
    const retainedJobId = getRetainedAddJobId(documentId)
    if (!retainedJobId) {
      setReconcilingRetainedJob(false)
      setRetainedReconcileFailed(false)
      return
    }
    let cancelled = false
    const controller = new AbortController()
    const targetDocumentId = documentId
    setReconcilingRetainedJob(true)
    setRetainedReconcileFailed(false)

    void (async () => {
      try {
        const latest = await fetchPdfJob(retainedJobId, { signal: controller.signal })
        if (
          cancelled
          || controller.signal.aborted
          || !hasRetainedAddJobId(targetDocumentId, retainedJobId)
        ) {
          return
        }
        if (latest.document_id !== targetDocumentId) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          setRetainedReconcileFailed(false)
          return
        }
        setAddRefusal((prev) => (prev?.code === 'import_in_progress' ? null : prev))
        setPollError(null)
        setRetainedReconcileFailed(false)
        setTrackedJobState({ job: latest, origin: 'user_add' })
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          await handleTrackedJobFinishedRef.current(targetDocumentId)
        }
      } catch (error) {
        if (
          cancelled
          || controller.signal.aborted
          || isAbortError(error)
          || !hasRetainedAddJobId(targetDocumentId, retainedJobId)
        ) {
          return
        }
        if (error instanceof ApiHttpError && error.httpStatus === 404) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, retainedJobId)
          setRetainedReconcileFailed(false)
          await handleTrackedJobFinishedRef.current(targetDocumentId)
        } else {
          // Fail closed while retained job status is unknown so stale 5-minute cached files are never re-offered.
          setRetainedReconcileFailed(true)
          setPollError('Could not check progress for adding files.')
        }
      } finally {
        if (!cancelled && !controller.signal.aborted) {
          setReconcilingRetainedJob(false)
        }
      }
    })()

    return () => {
      cancelled = true
      controller.abort()
    }
  }, [open, documentId, retainedRetryCount])

  // Adopt an existing server-side active job (e.g. waiting_for_supplements or an add started earlier).
  useEffect(() => {
    if (!open || !serverActiveJob) {
      return
    }
    setRetainedReconcileFailed(false)
    setPollError(null)
    setAddRefusal((prev) => (prev?.code === 'import_in_progress' ? null : prev))
    setTrackedJobState((current) => {
      if (current && current.job.job_id === serverActiveJob.job_id) {
        if (
          current.job.status !== serverActiveJob.status
          || current.job.updated_at !== serverActiveJob.updated_at
        ) {
          return { ...current, job: serverActiveJob }
        }
        return current
      }
      if (current && isActivePdfJobStatus(current.job.status)) {
        return current
      }
      return {
        job: serverActiveJob,
        origin: isSupplementAddJob(serverActiveJob) ? 'user_add' : 'server_active',
      }
    })
  }, [open, serverActiveJob])

  // Adopt a 202 Accepted manual supplement upload job so progress & completion share the same pipeline.
  useEffect(() => {
    if (!open || !acceptedUploadJob || acceptedUploadJob.document_id !== documentId) {
      return
    }
    setRetainedReconcileFailed(false)
    setPollError(null)
    setAddRefusal((prev) => (prev?.code === 'import_in_progress' ? null : prev))
    setTrackedJobState({ job: acceptedUploadJob, origin: 'user_add' })
    if (!isActivePdfJobStatus(acceptedUploadJob.status)) {
      deleteRetainedAddJobIdIfMatches(documentId, acceptedUploadJob.job_id)
      void handleTrackedJobFinishedRef.current(documentId)
    }
  }, [acceptedUploadJob, documentId, open])

  const trackedJob = trackedJobState?.job ?? null
  const trackedJobRef = useRef<PdfProcessingJob | null>(trackedJob)
  trackedJobRef.current = trackedJob
  const trackedJobId = trackedJob?.job_id ?? null
  const isTrackedJobActive = trackedJob !== null && isActivePdfJobStatus(trackedJob.status)
  const isTrackedJobPaused = trackedJob !== null && trackedJob.status === 'paused'
  const isTrackedJobPausedSupplementWait = trackedJob !== null && isPausedSupplementWaitJob(trackedJob)
  const trackedJobUpdatedAt = trackedJob?.updated_at ?? null
  const trackedJobKind = typeof trackedJob?.metadata?.job_kind === 'string' ? trackedJob.metadata.job_kind : null
  const trackedJobPauseReason = trackedJob ? getJobPauseReason(trackedJob) : null

  useEffect(() => {
    setCancellingJob(false)
    setCancelError(null)
    setResumeConflictMessage(null)
  }, [documentId, open, trackedJobId])

  useEffect(() => {
    if (!open || !trackedJobId || !isTrackedJobPausedSupplementWait) {
      return
    }
    const targetDocumentId = documentId
    const targetJobId = trackedJobId
    const controller = new AbortController()

    const applyResumed = (resumedJob: PdfProcessingJob) => {
      if (
        controller.signal.aborted
        || !mountedRef.current
        || activeDocumentIdRef.current !== targetDocumentId
        || resumedJob.job_id !== targetJobId
      ) {
        return
      }
      setTrackedJobState((current) =>
        current && current.job.job_id === resumedJob.job_id
          ? { ...current, job: resumedJob }
          : current,
      )
      setCancelError(null)
      setResumeConflictMessage(null)
      setPollError(null)
    }

    const reconcileConflict = async (conflictMessage?: string) => {
      try {
        const latest = await fetchPdfJob(targetJobId, { signal: controller.signal })
        if (
          controller.signal.aborted
          || !mountedRef.current
          || activeDocumentIdRef.current !== targetDocumentId
          || latest.document_id !== targetDocumentId
        ) {
          return
        }
        setTrackedJobState((current) =>
          current && current.job.job_id === latest.job_id
            ? { ...current, job: latest }
            : current,
        )
        if (latest.status === 'paused' && conflictMessage?.trim()) {
          setResumeConflictMessage(conflictMessage.trim())
        } else {
          setResumeConflictMessage(null)
        }
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(targetDocumentId, targetJobId)
          await handleTrackedJobFinishedRef.current(targetDocumentId)
        }
      } catch {
        if (!controller.signal.aborted && mountedRef.current && conflictMessage?.trim()) {
          setResumeConflictMessage(conflictMessage.trim())
        }
      }
    }

    const runAutoResume = () => {
      const currentJob = trackedJobRef.current
      if (!currentJob || currentJob.job_id !== targetJobId || !isPausedSupplementWaitJob(currentJob)) {
        return
      }
      autoResumePausedSupplementJobs([currentJob], {
        signal: controller.signal,
      })
    }

    const unsubscribe = subscribePausedSupplementResumeEvents((event) => {
      if (event.type === 'resumed' && event.job.job_id === targetJobId) {
        applyResumed(event.job)
      } else if (event.type === 'conflict' && event.jobId === targetJobId) {
        void reconcileConflict(event.message)
      }
    })

    const handleVisibleReturn = () => {
      if (document.visibilityState === 'hidden') {
        return
      }
      markVisibleTabReturn()
      runAutoResume()
    }

    runAutoResume()
    document.addEventListener('visibilitychange', handleVisibleReturn)
    window.addEventListener('focus', handleVisibleReturn)
    return () => {
      controller.abort()
      unsubscribe()
      document.removeEventListener('visibilitychange', handleVisibleReturn)
      window.removeEventListener('focus', handleVisibleReturn)
    }
  }, [
    documentId,
    isTrackedJobPausedSupplementWait,
    open,
    trackedJobId,
    trackedJobKind,
    trackedJobPauseReason,
    trackedJobUpdatedAt,
  ])

  const effectivePollDelayMs = isTrackedJobPaused
    ? Math.max(pollIntervalMs, PDF_JOB_FALLBACK_POLL_INTERVAL_MS)
    : pollIntervalMs

  useEffect(() => {
    if (!open || !trackedJobId || !isTrackedJobActive) {
      return
    }
    let cancelled = false
    let timerId: number | null = null
    const controller = new AbortController()
    const polledDocumentId = documentId

    const pollOnce = async () => {
      if (isTrackedJobPaused && document.visibilityState === 'hidden') {
        if (!cancelled) {
          timerId = window.setTimeout(() => {
            void pollOnce()
          }, effectivePollDelayMs)
        }
        return
      }
      try {
        const latest = await fetchPdfJob(trackedJobId, { signal: controller.signal })
        if (cancelled || controller.signal.aborted) {
          return
        }
        if (latest.document_id !== polledDocumentId) {
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          return
        }
        setTrackedJobState((current) =>
          current && current.job.job_id === latest.job_id
            ? { ...current, job: latest }
            : current,
        )
        if (latest.status !== 'paused') {
          setResumeConflictMessage(null)
        }
        setPollError(null)
        if (!isActivePdfJobStatus(latest.status)) {
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          await handleTrackedJobFinishedRef.current(polledDocumentId)
          return
        }
      } catch (error) {
        if (cancelled || controller.signal.aborted || isAbortError(error)) {
          return
        }
        if (error instanceof ApiHttpError && error.httpStatus === 404) {
          // Persist before awaiting active-jobs refetch so closing the dialog mid-refetch
          // still triggers a full refresh when reopening sees no active job.
          markPending404Refresh(polledDocumentId)
          const refetched = await refetchActiveJobsRef.current({ throwOnError: false })
          if (cancelled || controller.signal.aborted) {
            return
          }
          if (refetched.isError) {
            // Active-jobs refetch failed after 404: fail closed via activeJobsQuery.isError
            // and trigger a full refresh if a subsequent "Try again" or reopen confirms no active job remains.
            setPending404Refresh(true)
            setTrackedJobState(null)
            setPollError(null)
            return
          }
          deleteRetainedAddJobIdIfMatches(polledDocumentId, trackedJobId)
          const remainingActive =
            refetched.data?.find((job) => isActivePdfJobStatus(job.status)) ?? null
          if (remainingActive && remainingActive.job_id !== trackedJobId) {
            clearPending404Refresh(polledDocumentId)
            setPending404Refresh(false)
            setTrackedJobState({
              job: remainingActive,
              origin: isSupplementAddJob(remainingActive) ? 'user_add' : 'server_active',
            })
            setPollError(null)
          } else {
            setTrackedJobState(null)
            setPollError(null)
            await handleTrackedJobFinishedRef.current(polledDocumentId)
          }
          return
        }
        setPollError('Could not check progress for adding files.')
        return
      }
      if (!cancelled) {
        timerId = window.setTimeout(() => {
          void pollOnce()
        }, effectivePollDelayMs)
      }
    }

    timerId = window.setTimeout(() => {
      void pollOnce()
    }, effectivePollDelayMs)

    return () => {
      cancelled = true
      controller.abort()
      if (timerId !== null) {
        window.clearTimeout(timerId)
      }
    }
  }, [open, documentId, trackedJobId, isTrackedJobActive, isTrackedJobPaused, effectivePollDelayMs, pollRetryCount])

  const listingResult = listingQuery.data
  const sourceSizesByPaperFileId = useMemo(() => {
    if (listingResult?.kind !== 'listing') {
      return EMPTY_FILE_SIZES_BY_ID
    }
    const sizes = new Map<string, number>()
    for (const file of listingResult.listing.files) {
      if (file.in_this_paper && file.paper_file_id && file.size_bytes !== null) {
        sizes.set(file.paper_file_id, file.size_bytes)
      }
    }
    return sizes.size > 0 ? sizes : EMPTY_FILE_SIZES_BY_ID
  }, [listingResult])
  const others = useMemo(
    () => (listingResult?.kind === 'listing' ? listingResult.listing.files.filter((file) => !file.in_this_paper) : []),
    [listingResult],
  )
  const tickableOthers = useMemo(
    () => others.filter(isTickableOtherFile),
    [others],
  )

  const selectedFiles = useMemo(() => {
    const seen = new Set<string>()
    const chosen: TickablePaperSourceFile[] = []
    for (const file of tickableOthers) {
      if (selectedIds.has(file.provider_file_id) && !seen.has(file.provider_file_id)) {
        seen.add(file.provider_file_id)
        chosen.push(file)
      }
    }
    return chosen
  }, [selectedIds, tickableOthers])

  const isAddTrackedJob = trackedJob !== null && isAddTrackedJobState(trackedJobState)
  const serverJobStillActive =
    serverActiveJob !== null
    && !(
      trackedJob !== null
      && trackedJob.job_id === serverActiveJob.job_id
      && !isTrackedJobActive
    )
  const hasActiveJobForPaper = serverJobStillActive || isTrackedJobActive
  const showImportRunningNotice =
    (serverJobStillActive && !isSupplementAddJob(serverActiveJob) && serverActiveJob?.status !== 'paused')
    || (trackedJob !== null && !isAddTrackedJob && isTrackedJobActive && !isTrackedJobPaused)
  const activeJobsSettled =
    activeJobsQuery.isSuccess && activeJobsQuery.fetchStatus === 'idle'
  const paperBusyForRemoval =
    !open
    || !activeJobsSettled
    || hasActiveJobForPaper
    || submitting
    || cancellingJob
    || reconcilingRetainedJob
    || retainedReconcileFailed
    || pending404Refresh
    || refreshingAfterAdd

  const providerUploadBlocked = hasActiveJobForPaper || submitting || cancellingJob || refreshingAfterAdd

  useEffect(() => {
    onAddBusyChange(paperBusyForRemoval)
  }, [paperBusyForRemoval, onAddBusyChange])

  useEffect(() => {
    onUploadBlockedChange(providerUploadBlocked)
  }, [providerUploadBlocked, onUploadBlockedChange])

  useEffect(() => {
    onSourceFileSizesChange(documentId, open ? sourceSizesByPaperFileId : EMPTY_FILE_SIZES_BY_ID)
  }, [documentId, onSourceFileSizesChange, open, sourceSizesByPaperFileId])

  useEffect(() => () => {
    onAddBusyChange(true)
    onUploadBlockedChange(false)
    onSourceFileSizesChange(documentId, EMPTY_FILE_SIZES_BY_ID)
  }, [documentId, onAddBusyChange, onSourceFileSizesChange, onUploadBlockedChange])

  const showTickboxes =
    isPaperCompleted
    && !hasActiveJobForPaper
    && activeJobsSettled
    && !listingQuery.isFetching
    && !reconcilingRetainedJob
    && !retainedReconcileFailed
    && !pending404Refresh
    && !refreshingAfterAdd

  // Complete a deferred 404 reconciliation once a subsequent active-jobs retry or reopen succeeds empty.
  useEffect(() => {
    if (!open || !pending404Refresh || !activeJobsSettled) {
      return
    }
    clearPending404Refresh(documentId)
    setPending404Refresh(false)
    if (!hasActiveJobForPaper) {
      pendingAddJobIdsByDocument.delete(documentId)
      void handleTrackedJobFinishedRef.current(documentId)
    }
  }, [open, pending404Refresh, activeJobsSettled, hasActiveJobForPaper, documentId])

  // Clear N35 (409 import_in_progress) whenever an authoritative active-jobs lookup settles empty
  // (immediately after 409 or after a 500 -> "Try again" retry), so N35 never sits beside enabled tickboxes.
  useEffect(() => {
    if (
      open
      && activeJobsSettled
      && !hasActiveJobForPaper
      && !submitting
      && addRefusal?.code === 'import_in_progress'
    ) {
      setAddRefusal(null)
    }
  }, [open, activeJobsSettled, hasActiveJobForPaper, submitting, addRefusal])

  const handleToggleSelect = useCallback((providerFileId: string) => {
    setAddRefusal(null)
    setSelectedIds((previous) => {
      const next = new Set(previous)
      if (next.has(providerFileId)) {
        next.delete(providerFileId)
      } else {
        next.add(providerFileId)
      }
      return next
    })
  }, [])

  const submitFilesToAdd = useCallback(async (filesToSubmit: readonly TickablePaperSourceFile[]) => {
    if (
      !isPaperCompleted
      || filesToSubmit.length === 0
      || submitting
      || cancellingJob
      || isRemovalBusy
      || hasActiveJobForPaper
      || !activeJobsSettled
      || listingQuery.isFetching
      || reconcilingRetainedJob
      || retainedReconcileFailed
      || pending404Refresh
      || refreshingAfterAdd
    ) {
      return
    }
    submitAbortControllerRef.current?.abort()
    const controller = new AbortController()
    submitAbortControllerRef.current = controller

    setSubmitting(true)
    setAddRefusal(null)
    setPollError(null)

    try {
      const acceptedJob = await addDocumentSourceFiles(
        documentId,
        {
          files: filesToSubmit.map(({ provider_file_id, md5, converted_md5 }) => ({
            provider_file_id,
            md5,
            converted_md5,
          })),
        },
        { signal: controller.signal },
      )
      if (controller.signal.aborted || !mountedRef.current || activeDocumentIdRef.current !== documentId) {
        return
      }
      setSelectedIds(new Set())
      setTrackedJobState({ job: acceptedJob, origin: 'user_add' })
      setSubmitting(false)
      if (isActivePdfJobStatus(acceptedJob.status)) {
        setRetainedAddJobId(documentId, acceptedJob.job_id)
        void queryClient.invalidateQueries({
          queryKey: paperFilesQueryKey(documentId),
          refetchType: 'none',
        })
        publishPaperFilesRefresh(documentId)
      } else {
        pendingAddJobIdsByDocument.delete(documentId)
        await handleTrackedJobFinishedRef.current(documentId)
      }
    } catch (error) {
      if (
        controller.signal.aborted
        || !mountedRef.current
        || activeDocumentIdRef.current !== documentId
        || isAbortError(error)
      ) {
        return
      }
      if (error instanceof AuthenticationError) {
        setSubmitting(false)
        const signInText =
          listingRefusalText('document_source_curator_token_unavailable', 409, provider)
          ?? 'Sign in again to add files to this paper.'
        setAddRefusal({ code: 'authentication_required', text: signInText, retryable: false })
        return
      }
      if (error instanceof AddDocumentSourceFilesError) {
        if (error.code === 'document_source_import_disabled') {
          setSubmitting(false)
          setImportDisabled(true)
          void queryClient.invalidateQueries({ queryKey: paperSourceFilesQueryKey(documentId) })
          return
        }
        if (error.code !== null) {
          const text = addFilesRefusalText(error.code, {
            provider,
            providerShortLabel: shortProvider,
            httpStatus: error.httpStatus,
            limitValue: error.limitValue,
          })
          if (error.code === 'import_in_progress') {
            if (text !== null) {
              setAddRefusal({ code: error.code, text, retryable: false })
            }
            // Keep submitting=true across the follow-up active-jobs lookup so the clearing effect
            // only runs against the settled follow-up result (empty clears N35; 500 keeps N35 until Try again).
            await refetchActiveJobsRef.current({ throwOnError: false })
            if (
              !controller.signal.aborted
              && mountedRef.current
              && activeDocumentIdRef.current === documentId
            ) {
              setSubmitting(false)
            }
            return
          }
          setSubmitting(false)
          if (text !== null) {
            const retryable =
              error.code === 'file_removal_unfinished'
              || (error.code === 'document_source_curator_token_unavailable' && error.httpStatus === 503)
            setAddRefusal({ code: error.code, text, retryable })
          }
          return
        }
      }
      setSubmitting(false)
      setAddRefusal({ code: null, text: 'Could not add files to this paper.', retryable: true })
    } finally {
      if (submitAbortControllerRef.current === controller) {
        submitAbortControllerRef.current = null
      }
    }
  }, [
    activeJobsSettled,
    cancellingJob,
    documentId,
    hasActiveJobForPaper,
    isPaperCompleted,
    isRemovalBusy,
    listingQuery.isFetching,
    pending404Refresh,
    provider,
    queryClient,
    reconcilingRetainedJob,
    refreshingAfterAdd,
    retainedReconcileFailed,
    shortProvider,
    submitting,
  ])

  const handleAddSelected = useCallback(
    () => submitFilesToAdd(selectedFiles),
    [selectedFiles, submitFilesToAdd],
  )

  const handleCancelTrackedJob = useCallback(async () => {
    if (!trackedJob || cancellingJob) {
      return
    }
    const targetDocumentId = documentId
    const targetJobId = trackedJob.job_id
    setCancellingJob(true)
    setCancelError(null)
    try {
      const response = await cancelPdfJob(targetJobId)
      if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
        return
      }
      setTrackedJobState((current) =>
        current && current.job.job_id === targetJobId
          ? { ...current, job: response.job }
          : { job: response.job, origin: isSupplementAddJob(response.job) ? 'user_add' : 'server_active' },
      )
      setPollError(null)
      await queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] })
      if (!isActivePdfJobStatus(response.job.status)) {
        deleteRetainedAddJobIdIfMatches(targetDocumentId, targetJobId)
        await handleTrackedJobFinishedRef.current(targetDocumentId)
      }
    } catch (error) {
      if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
        return
      }
      setCancelError(error instanceof Error ? error.message : 'Could not cancel this job.')
    } finally {
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setCancellingJob(false)
      }
    }
  }, [cancellingJob, documentId, queryClient, trackedJob])

  const handleRetryPoll = useCallback(() => {
    setPollError(null)
    setPollRetryCount((count) => count + 1)
  }, [])

  const handleRetryRetainedOrActiveJobs = useCallback(() => {
    setPollError(null)
    setRetainedReconcileFailed(false)
    setRetainedRetryCount((count) => count + 1)
    void activeJobsQuery.refetch()
  }, [activeJobsQuery])

  const activeJobsErrorAlert =
    activeJobsQuery.isError && !hasActiveJobForPaper && !pollError ? (
      <Alert
        severity="warning"
        action={(
          <Button size="small" color="inherit" onClick={() => void activeJobsQuery.refetch()}>
            {TRY_AGAIN_BUTTON_TEXT}
          </Button>
        )}
      >
        Could not check whether this paper has an active import.
      </Alert>
    ) : null

  const trackedProgress = useMemo(() => {
    const rawTrackedProgress = trackedJob
      ? parseSupplementJobProgress(trackedJob.metadata, { currentStage: trackedJob.current_stage })
      : null
    return rawTrackedProgress
      ? (isActivelyWaitingForSupplementsJob(trackedJob)
        ? rawTrackedProgress
        : { ...rawTrackedProgress, supplement_wait_ends_at: null })
      : null
  }, [trackedJob])
  const retryableLeftOutFiles = useMemo(() => {
    if (
      !trackedJob
      || isTrackedJobActive
      || !trackedProgress
      || !hasLeftOutSupplements(trackedProgress)
    ) {
      return []
    }
    const leftOutIds = new Set(
      trackedProgress.supplements
        .filter((entry) => entry.recognized && entry.state === 'left_out')
        .map((entry) => entry.provider_file_id),
    )
    return tickableOthers.filter((file) => leftOutIds.has(file.provider_file_id))
  }, [isTrackedJobActive, tickableOthers, trackedJob, trackedProgress])
  const showRetryLeftOutAction = showTickboxes && retryableLeftOutFiles.length > 0
  const terminalAddAlertText =
    isAddTrackedJob && !isTrackedJobActive && (trackedJob.status === 'failed' || trackedJob.status === 'cancelled')
      ? trackedJob.error_message || trackedJob.message || (trackedJob.status === 'cancelled' ? 'Cancelled' : 'Adding files failed.')
      : null

  const pausedJobAlert = isTrackedJobPaused ? (
    <Alert
      severity="warning"
      action={(
        <Button
          size="small"
          color="error"
          variant="outlined"
          disabled={cancellingJob}
          onClick={() => void handleCancelTrackedJob()}
        >
          {cancellingJob ? 'Cancelling...' : 'Cancel'}
        </Button>
      )}
    >
      <Stack direction="row" spacing={1} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
        <Chip size="small" label={PAUSED_SUPPLEMENT_WAIT_CHIP_LABEL} color="warning" />
        <Typography variant="body2">
          {resumeConflictMessage
            || getPausedSupplementResumeConflictMessage(trackedJob)
            || PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT}
        </Typography>
      </Stack>
    </Alert>
  ) : null

  const retryLeftOutAction = showRetryLeftOutAction ? (
    <Box>
      <Button
        size="small"
        variant="outlined"
        disabled={submitting || cancellingJob || isRemovalBusy}
        onClick={() => void submitFilesToAdd(retryableLeftOutFiles)}
      >
        {retryLeftOutFilesButtonText(retryableLeftOutFiles.length)}
      </Button>
    </Box>
  ) : null

  const trackedJobSection = trackedJob ? (
    isAddTrackedJob ? (
      <Stack spacing={1} aria-live="polite">
        <Typography variant="subtitle2">
          {LIBRARY_ADD_TEXT.addingFilesHeading}
        </Typography>
        {pausedJobAlert ? pausedJobAlert : isTrackedJobActive ? (
          <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
            <CircularProgress size={14} />
            <Typography variant="body2" color="text.secondary">
              {trackedJob.message || 'Adding files...'}
            </Typography>
          </Stack>
        ) : terminalAddAlertText ? (
          <Alert severity={trackedJob.status === 'failed' ? 'warning' : 'info'}>
            {terminalAddAlertText}
          </Alert>
        ) : trackedJob.message ? (
          <Typography variant="body2" color="text.secondary">
            {trackedJob.message}
          </Typography>
        ) : null}
        {cancelError ? (
          <Alert severity="error" onClose={() => setCancelError(null)}>
            {cancelError}
          </Alert>
        ) : null}
        <SupplementFilesList
          progress={trackedProgress}
          currentStage={trackedJob.current_stage}
          providerShortLabel={shortProvider}
          providerLabel={provider}
        />
        {retryLeftOutAction}
        {pollError ? (
          <Alert
            severity="warning"
            action={(
              <Button size="small" color="inherit" onClick={handleRetryPoll}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            )}
          >
            {pollError}
          </Alert>
        ) : null}
      </Stack>
    ) : (pausedJobAlert || trackedProgress || pollError || cancelError) ? (
      <Stack spacing={1} aria-live="polite">
        {pausedJobAlert}
        {cancelError ? (
          <Alert severity="error" onClose={() => setCancelError(null)}>
            {cancelError}
          </Alert>
        ) : null}
        <SupplementFilesList
          progress={trackedProgress}
          currentStage={trackedJob.current_stage}
          providerShortLabel={shortProvider}
          providerLabel={provider}
        />
        {retryLeftOutAction}
        {pollError ? (
          <Alert
            severity="warning"
            action={(
              <Button size="small" color="inherit" onClick={handleRetryPoll}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            )}
          >
            {pollError}
          </Alert>
        ) : null}
      </Stack>
    ) : null
  ) : pollError ? (
    <Alert
      severity="warning"
      action={(
        <Button size="small" color="inherit" onClick={handleRetryRetainedOrActiveJobs}>
          {TRY_AGAIN_BUTTON_TEXT}
        </Button>
      )}
    >
      {pollError}
    </Alert>
  ) : null

  if (importDisabled) {
    if (!activeJobsErrorAlert && !trackedJobSection) {
      return null
    }
    return (
      <Stack spacing={1.5}>
        {activeJobsErrorAlert}
        {trackedJobSection}
      </Stack>
    )
  }

  if (listingQuery.isPending) {
    return (
      <Stack spacing={1.5}>
        {activeJobsErrorAlert}
        {trackedJobSection}
        <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
          <CircularProgress size={14} />
          <Typography variant="body2">{`Checking ${provider} for this paper's files...`}</Typography>
        </Stack>
      </Stack>
    )
  }
  if (listingQuery.isError) {
    const isContractError = listingQuery.error instanceof PaperSourceFilesContractError
    return (
      <Stack spacing={1.5}>
        {activeJobsErrorAlert}
        {trackedJobSection}
        <Alert
          severity="warning"
          action={
            isContractError ? undefined : (
              <Button size="small" color="inherit" onClick={() => void listingQuery.refetch()}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            )
          }
        >
          {isContractError
            ? LISTING_UNREADABLE_TEXT(provider)
            : `Could not check ${provider} for this paper's files.`}
        </Alert>
      </Stack>
    )
  }

  const result = listingQuery.data
  if (result.kind === 'refused') {
    const text = result.code === 'not_imported_from_provider'
      ? uploadedPaperFilesText(shortProvider)
      : listingRefusalText(result.code, result.httpStatus, provider)
    if (!text && !activeJobsErrorAlert && !trackedJobSection) {
      return null
    }
    return (
      <Stack spacing={1.5}>
        {activeJobsErrorAlert}
        {trackedJobSection}
        {text ? <Alert severity="info">{text}</Alert> : null}
      </Stack>
    )
  }

  const showRefusalAlert =
    addRefusal !== null
    && !(showImportRunningNotice && addRefusal.code === 'import_in_progress')
  const canRetryAddRefusal = Boolean(
    addRefusal?.retryable && selectedFiles.length > 0 && showTickboxes && !submitting && !isRemovalBusy,
  )

  return (
    <Stack spacing={1.5}>
      {showImportRunningNotice ? (
        <Alert severity="info">{LIBRARY_ADD_TEXT.importStillRunning}</Alert>
      ) : null}

      {activeJobsErrorAlert}

      {trackedJobSection}

      {showRefusalAlert ? (
        <Alert
          severity="warning"
          action={
            canRetryAddRefusal ? (
              <Button size="small" color="inherit" onClick={() => void handleAddSelected()}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            ) : undefined
          }
        >
          {addRefusal.text}
        </Alert>
      ) : null}

      <Box>
        <Typography variant="subtitle2" gutterBottom>
          {`Also in ${provider}`}
        </Typography>
        {others.length === 0 ? (
          <Typography variant="body2" color="text.secondary">
            {`${provider} has no other files for this paper.`}
          </Typography>
        ) : (
          <Box
            component="ul"
            role="list"
            aria-label={`Files in ${provider} not in this paper`}
            sx={{ listStyle: 'none', m: 0, pl: 0 }}
          >
            {others.map((file) => {
              const canSelect = showTickboxes && isTickableOtherFile(file)
              return (
                <SourceFileRow
                  key={file.provider_file_id}
                  file={file}
                  provider={provider}
                  canSelect={canSelect}
                  selected={canSelect && selectedIds.has(file.provider_file_id)}
                  selectionDisabled={submitting || isRemovalBusy}
                  onToggleSelect={handleToggleSelect}
                />
              )
            })}
          </Box>
        )}
        {showTickboxes && tickableOthers.length > 0 ? (
          <Box sx={{ mt: 1.5 }}>
            <Button
              variant="contained"
              size="small"
              disabled={selectedFiles.length === 0 || submitting || isRemovalBusy}
              onClick={() => void handleAddSelected()}
            >
              {addFilesButtonText(selectedFiles.length)}
            </Button>
          </Box>
        ) : null}
        {result.listing.not_shown_count > 0 ? (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
            {notShownText(result.listing.not_shown_count, provider)}
          </Typography>
        ) : null}
        {result.listing.duplicate_copies_count > 0 ? (
          <Typography variant="body2" color="text.secondary">
            {duplicateCopiesText(result.listing.duplicate_copies_count)}
          </Typography>
        ) : null}
      </Box>
    </Stack>
  )
}

export default function DocumentFilesSection({
  documentId,
  documentTitle,
  providerLabel,
  providerShortLabel,
  providerReferenceKey,
  configuredProviderShortLabel,
  processingStatus,
  open,
  onFilesChanged,
  pollIntervalMs,
}: DocumentFilesSectionProps) {
  const effectivePollIntervalMs = pollIntervalMs ?? PDF_PROGRESS_POLL_INTERVAL_MS
  const nonProviderPollIntervalMs = pollIntervalMs ?? PDF_JOB_FALLBACK_POLL_INTERVAL_MS
  const queryClient = useQueryClient()
  const isPaperCompleted = processingStatus?.toLowerCase() === 'completed'

  const [providerPaperBusy, setProviderPaperBusy] = useState(true)
  const [providerUploadBlocked, setProviderUploadBlocked] = useState(false)
  const [sourceFileSizesState, setSourceFileSizesState] = useState<{
    documentId: string
    sizesByFileId: ReadonlyMap<string, number>
  }>(() => ({ documentId, sizesByFileId: EMPTY_FILE_SIZES_BY_ID }))
  const [nonProviderPaperBusy, setNonProviderPaperBusy] = useState(true)
  const [nonProviderActiveJob, setNonProviderActiveJob] = useState<PdfProcessingJob | null>(null)
  const [manualUploadJobBusy, setManualUploadJobBusy] = useState(false)
  const [nonProviderTrackerLatchedDocId, setNonProviderTrackerLatchedDocId] = useState<string | null>(
    () => (!providerLabel && open && getRetainedAddJobId(documentId) !== null ? documentId : null),
  )
  const [uploadDialogOpen, setUploadDialogOpen] = useState(false)
  const [acceptedUploadJob, setAcceptedUploadJob] = useState<PdfProcessingJob | null>(null)
  const [removalDialog, setRemovalDialog] = useState<RemovalDialogState>(null)
  const [refreshingAfterRemoval, setRefreshingAfterRemoval] = useState(false)
  const [removalResetSeq, setRemovalResetSeq] = useState(0)
  const [downloadingFileIds, setDownloadingFileIds] = useState<Set<string>>(() => new Set())
  const [downloadError, setDownloadError] = useState<string | null>(null)

  const mountedRef = useRef(true)
  const activeDocumentIdRef = useRef(documentId)
  activeDocumentIdRef.current = documentId
  const onFilesChangedRef = useRef(onFilesChanged)
  onFilesChangedRef.current = onFilesChanged
  const precheckAbortControllerRef = useRef<AbortController | null>(null)
  const downloadingFileIdsRef = useRef<Set<string>>(new Set())
  const downloadAbortControllersRef = useRef<Map<string, AbortController>>(new Map())

  const abortAllDownloads = useCallback(() => {
    for (const controller of downloadAbortControllersRef.current.values()) {
      controller.abort()
    }
    downloadAbortControllersRef.current.clear()
    downloadingFileIdsRef.current.clear()
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      precheckAbortControllerRef.current?.abort()
      precheckAbortControllerRef.current = null
      abortAllDownloads()
    }
  }, [abortAllDownloads])

  useEffect(() => {
    precheckAbortControllerRef.current?.abort()
    precheckAbortControllerRef.current = null
    abortAllDownloads()
    setUploadDialogOpen(false)
    setRemovalDialog(null)
    setRefreshingAfterRemoval(false)
    setDownloadingFileIds(new Set())
    setDownloadError(null)
    if (!open) {
      setAcceptedUploadJob(null)
      setNonProviderActiveJob(null)
      setManualUploadJobBusy(false)
      setNonProviderTrackerLatchedDocId(null)
      return
    }
    // Preserve state reported by child mount effects for the current document (e.g. a warm
    // cached active job on reopen or document switch) while dropping any other document's state.
    setAcceptedUploadJob((current) => (current?.document_id === documentId ? current : null))
    setNonProviderActiveJob((current) => (current?.document_id === documentId ? current : null))
    if (providerLabel) {
      setManualUploadJobBusy(false)
      setNonProviderTrackerLatchedDocId(null)
      setSourceFileSizesState((current) => (
        current.documentId === documentId
          ? current
          : { documentId, sizesByFileId: EMPTY_FILE_SIZES_BY_ID }
      ))
    } else {
      setSourceFileSizesState({ documentId, sizesByFileId: EMPTY_FILE_SIZES_BY_ID })
      setNonProviderTrackerLatchedDocId((current) =>
        current === documentId || getRetainedAddJobId(documentId) !== null ? documentId : null,
      )
    }
  }, [abortAllDownloads, documentId, open, providerLabel])

  const filesQuery = useQuery({
    queryKey: paperFilesQueryKey(documentId),
    queryFn: ({ signal }) => fetchPaperFilesForQuery(documentId, signal),
    enabled: open,
    retry: false,
    refetchOnWindowFocus: false,
  })

  const paperFiles = useMemo(() => filesQuery.data?.files ?? [], [filesQuery.data?.files])
  const hasRemovableSupplement = useMemo(
    () => paperFiles.some((file) => canShowRemoveForFile(file, paperFiles)),
    [paperFiles],
  )
  const needsNonProviderActiveJobs =
    open && !providerLabel && (hasRemovableSupplement || (isPaperCompleted && !filesQuery.isPending))

  const refreshPaperSurfaces = useCallback(
    async (
      targetDocumentId: string,
      options?: { invalidateFilesOnFailure?: boolean },
    ) => {
      // Track a monotonic generation and abort any older direct `/files` refresh for this
      // paper so an earlier mutation's slow response can never overwrite a newer removal in
      // query cache or the open viewer.
      const refreshGeneration = ++nextViewerRefreshGeneration
      latestViewerRefreshGenerationByDocument.set(targetDocumentId, refreshGeneration)
      activeViewerRefreshControllerByDocument.get(targetDocumentId)?.abort()
      activeViewerRecoveryByDocument.delete(targetDocumentId)
      const directRefreshController = new AbortController()
      activeViewerRefreshControllerByDocument.set(targetDocumentId, directRefreshController)
      const isLatestGeneration = () =>
        latestViewerRefreshGenerationByDocument.get(targetDocumentId) === refreshGeneration

      // Cancel any older in-flight viewer /files query first so it cannot resolve later and
      // overwrite the fresher payload while the dialog stays open, then fetch fresh viewer
      // files directly (not bound to an unmount-cancelling query observer) so closing the
      // dialog mid-completion still populates the cache and publishes the viewer refresh.
      const viewerRefreshPromise = (async () => {
        try {
          try {
            await queryClient.cancelQueries({ queryKey: paperFilesQueryKey(targetDocumentId) })
          } catch {
            // Best-effort cancellation; still fetch the fresh viewer file list.
          }
          if (directRefreshController.signal.aborted || !isLatestGeneration()) {
            return
          }
          const fetchOrder = ++paperFilesFetchOrderCounter
          try {
            const payload = await fetchViewerFiles(targetDocumentId, directRefreshController.signal)
            if (directRefreshController.signal.aborted || !isLatestGeneration()) {
              return
            }
            const latestApplied = latestAppliedPaperFilesFetchOrderByDocument.get(targetDocumentId)
            clearPendingViewerRefresh(targetDocumentId)
            if (latestApplied && fetchOrder < latestApplied.order) {
              // A newer manual refresh ("Refresh details") already resolved while this
              // post-mutation GET was in flight; keep that fresher payload and publish
              // the viewer notification once directly from its retained file list.
              showPaperFilesInViewer(
                targetDocumentId,
                latestApplied.files,
                { refreshOnlyIfOpen: true },
              )
              return
            }
            latestAppliedPaperFilesFetchOrderByDocument.set(targetDocumentId, {
              order: fetchOrder,
              files: payload.files,
            })
            queryClient.setQueryData(paperFilesQueryKey(targetDocumentId), payload)
            showPaperFilesInViewer(targetDocumentId, payload.files, { refreshOnlyIfOpen: true })
          } catch {
            if (directRefreshController.signal.aborted || !isLatestGeneration()) {
              return
            }
            const latestApplied = latestAppliedPaperFilesFetchOrderByDocument.get(targetDocumentId)
            if (latestApplied && fetchOrder < latestApplied.order) {
              clearPendingViewerRefresh(targetDocumentId)
              showPaperFilesInViewer(targetDocumentId, latestApplied.files, {
                refreshOnlyIfOpen: true,
              })
              return
            }
            if (!options?.invalidateFilesOnFailure) {
              return
            }
            markPendingViewerRefresh(targetDocumentId, refreshGeneration)
            // Share ONE unmount-surviving recovery request per (documentId, generation) bound
            // only to `directRefreshController.signal` (never to dialog unmount/close), so
            // closing the dialog mid-recovery still updates cache + open viewer and reopening
            // during recovery awaits the same GET without issuing a duplicate request.
            const recoveryFetchOrder = ++paperFilesFetchOrderCounter
            const recoveryPromise = Promise.resolve().then(async (): Promise<ViewerFilesPayload> => {
              try {
                const recoveredPayload = await fetchViewerFiles(
                  targetDocumentId,
                  directRefreshController.signal,
                )
                if (
                  !directRefreshController.signal.aborted
                  && isLatestGeneration()
                  && recoveryFetchOrder >= (
                    latestAppliedPaperFilesFetchOrderByDocument.get(targetDocumentId)?.order ?? 0
                  )
                ) {
                  latestAppliedPaperFilesFetchOrderByDocument.set(targetDocumentId, {
                    order: recoveryFetchOrder,
                    files: recoveredPayload.files,
                  })
                  const shouldPublishViewer = consumePendingViewerRefresh(
                    targetDocumentId,
                    refreshGeneration,
                  )
                  queryClient.setQueryData(paperFilesQueryKey(targetDocumentId), recoveredPayload)
                  if (shouldPublishViewer) {
                    showPaperFilesInViewer(targetDocumentId, recoveredPayload.files, {
                      refreshOnlyIfOpen: true,
                    })
                  }
                }
                return recoveredPayload
              } finally {
                if (activeViewerRecoveryByDocument.get(targetDocumentId)?.promise === recoveryPromise) {
                  activeViewerRecoveryByDocument.delete(targetDocumentId)
                  pruneViewerRefreshGenerationIfIdle(targetDocumentId)
                }
              }
            })
            activeViewerRecoveryByDocument.set(targetDocumentId, {
              generation: refreshGeneration,
              fetchOrder: recoveryFetchOrder,
              promise: recoveryPromise,
            })

            const hasActiveFilesObserver =
              queryClient.getQueryCache().find({
                queryKey: paperFilesQueryKey(targetDocumentId),
                type: 'active',
              }) !== undefined
            if (hasActiveFilesObserver) {
              await Promise.allSettled([
                queryClient.invalidateQueries({ queryKey: paperFilesQueryKey(targetDocumentId) }),
                recoveryPromise,
              ])
            } else {
              await Promise.allSettled([
                queryClient.invalidateQueries({
                  queryKey: paperFilesQueryKey(targetDocumentId),
                  refetchType: 'none',
                }),
                recoveryPromise,
              ])
            }
          }
        } finally {
          if (
            activeViewerRefreshControllerByDocument.get(targetDocumentId)
            === directRefreshController
          ) {
            activeViewerRefreshControllerByDocument.delete(targetDocumentId)
          }
          pruneViewerRefreshGenerationIfIdle(targetDocumentId)
        }
      })()

      // Cancel any older in-flight /source-files query before invalidating so a slow
      // pre-mutation listing cannot land afterwards and sit fresh for PAPER_SOURCE_FILES_STALE_MS.
      const sourceFilesRefreshPromise = (async () => {
        try {
          await queryClient.cancelQueries({ queryKey: paperSourceFilesQueryKey(targetDocumentId) })
        } catch {
          // Best-effort cancellation; still invalidate cached source listing.
        }
        await queryClient.invalidateQueries({ queryKey: paperSourceFilesQueryKey(targetDocumentId) })
      })()

      await Promise.allSettled([
        viewerRefreshPromise,
        sourceFilesRefreshPromise,
        queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: ['documents'] }),
        queryClient.invalidateQueries({ queryKey: ['document', targetDocumentId] }),
        queryClient.invalidateQueries({ queryKey: ['curation-workspace'], refetchType: 'none' }),
      ])
    },
    [queryClient],
  )

  const handleNonProviderActiveJobChange = useCallback(
    (targetDocumentId: string, job: PdfProcessingJob | null) => {
      if (targetDocumentId !== activeDocumentIdRef.current) {
        return
      }
      setNonProviderActiveJob(job)
      if (job && isSupplementAddJob(job)) {
        setNonProviderTrackerLatchedDocId(targetDocumentId)
        setAcceptedUploadJob((current) => {
          if (current && current.document_id === targetDocumentId && current.job_id === job.job_id) {
            return current
          }
          if (
            current
            && current.document_id === targetDocumentId
            && isActivePdfJobStatus(current.status)
          ) {
            return current
          }
          return job
        })
      }
    },
    [],
  )

  const handleManualTrackedJobChange = useCallback((job: PdfProcessingJob | null) => {
    setAcceptedUploadJob((current) => {
      if (job === null) {
        return null
      }
      if (job.document_id !== activeDocumentIdRef.current) {
        return current
      }
      return job
    })
  }, [])

  const handleSourceFileSizesChange = useCallback(
    (targetDocumentId: string, sizesByFileId: ReadonlyMap<string, number>) => {
      if (targetDocumentId !== activeDocumentIdRef.current) {
        return
      }
      setSourceFileSizesState({ documentId: targetDocumentId, sizesByFileId })
    },
    [],
  )

  const handleSupplementUploaded = useCallback(
    (response: SupplementUploadResponse) => {
      const targetDocumentId = documentId
      const notifyFilesChanged = onFilesChangedRef.current

      if (response.status === 'ready') {
        void (async () => {
          await refreshPaperSurfaces(targetDocumentId, { invalidateFilesOnFailure: true })
          await queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] })
          dispatchDocumentsListInvalidated(notifyFilesChanged)
        })()
        return
      }

      const acceptedJob = response.job ?? null
      if (acceptedJob) {
        if (isActivePdfJobStatus(acceptedJob.status)) {
          setRetainedAddJobId(targetDocumentId, acceptedJob.job_id)
          publishPaperFilesRefresh(targetDocumentId)
        }
        setAcceptedUploadJob(acceptedJob)
        if (!providerLabel) {
          setNonProviderTrackerLatchedDocId(targetDocumentId)
        }
      }

      void Promise.allSettled([
        queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] }),
        queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: paperFilesQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: paperSourceFilesQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(targetDocumentId) }),
        queryClient.invalidateQueries({ queryKey: ['documents'] }),
        queryClient.invalidateQueries({ queryKey: ['document', targetDocumentId] }),
        queryClient.invalidateQueries({ queryKey: ['curation-workspace'], refetchType: 'none' }),
      ]).then(() => {
        dispatchDocumentsListInvalidated(notifyFilesChanged)
      })
    },
    [documentId, providerLabel, queryClient, refreshPaperSurfaces],
  )

  const runPostRemovalRefresh = useCallback(
    async (targetDocumentId: string, notifyFilesChanged?: () => void) => {
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setRefreshingAfterRemoval(true)
        setRemovalResetSeq((count) => count + 1)
      }
      try {
        await refreshPaperSurfaces(targetDocumentId, { invalidateFilesOnFailure: true })
      } finally {
        dispatchDocumentsListInvalidated(notifyFilesChanged)
        if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
          setRefreshingAfterRemoval(false)
        }
      }
    },
    [refreshPaperSurfaces],
  )

  const activeSourceFileSizes =
    open && providerLabel && sourceFileSizesState.documentId === documentId
      ? sourceFileSizesState.sizesByFileId
      : EMPTY_FILE_SIZES_BY_ID
  const activeNonProviderJob =
    open && nonProviderActiveJob?.document_id === documentId ? nonProviderActiveJob : null
  const activeAcceptedUploadJob =
    open && acceptedUploadJob?.document_id === documentId ? acceptedUploadJob : null
  const isRemovalBusy = removalDialog !== null || refreshingAfterRemoval
  const activeJobsOrAddBusy = providerLabel
    ? providerPaperBusy
    : ((needsNonProviderActiveJobs && nonProviderPaperBusy) || manualUploadJobBusy)
  const uploadDisabled =
    isRemovalBusy
    || (providerLabel
      ? providerUploadBlocked
      : (manualUploadJobBusy || activeNonProviderJob !== null))
  const showNonProviderUploadJobTracker =
    open
    && !providerLabel
    && (
      nonProviderTrackerLatchedDocId === documentId
      || activeAcceptedUploadJob !== null
      || getRetainedAddJobId(documentId) !== null
    )
  const baseRemovalBlocked =
    !isPaperCompleted
    || activeJobsOrAddBusy
    || refreshingAfterRemoval
    || filesQuery.isFetching
  const removeDisabled = baseRemovalBlocked || removalDialog !== null

  const runRemovalPrecheck = useCallback(
    async (file: ViewerFile) => {
      const targetDocumentId = documentId
      const notifyFilesChanged = onFilesChangedRef.current
      precheckAbortControllerRef.current?.abort()
      const controller = new AbortController()
      precheckAbortControllerRef.current = controller

      setRemovalDialog({ file, phase: 'checking' })

      try {
        const check = await checkDocumentFileRemoval(targetDocumentId, file.file_id, controller.signal)
        if (
          controller.signal.aborted
          || !mountedRef.current
          || activeDocumentIdRef.current !== targetDocumentId
        ) {
          return
        }
        if (!check.removable) {
          setRemovalDialog({
            file,
            phase: 'refused',
            code: check.error,
            text: fileRemovalRefusalText(check.error, { sessionCount: check.session_ids?.length }),
          })
          if (check.error === 'file_not_in_paper') {
            void runPostRemovalRefresh(targetDocumentId, notifyFilesChanged)
          } else if (check.error === 'import_in_progress') {
            void queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(targetDocumentId) })
          }
          return
        }
        setRemovalDialog({
          file,
          phase: 'confirm',
          check,
          submitting: false,
          error: null,
        })
      } catch (error) {
        if (
          controller.signal.aborted
          || !mountedRef.current
          || activeDocumentIdRef.current !== targetDocumentId
          || isAbortError(error)
        ) {
          return
        }
        if (error instanceof AuthenticationError) {
          setRemovalDialog({
            file,
            phase: 'check_error',
            text: 'Sign in again to remove files from this paper.',
            retryable: false,
          })
          return
        }
        if (error instanceof DocumentFileRemovalError) {
          const mapped = fileRemovalHttpErrorText({
            httpStatus: error.httpStatus,
            code: error.code,
            sessionCount: error.sessionIds.length,
            fallbackText: 'Could not check whether this file can be removed.',
          })
          if (mapped.code !== null) {
            setRemovalDialog({
              file,
              phase: 'refused',
              code: mapped.code,
              text: mapped.text,
            })
            if (mapped.code === 'file_not_in_paper') {
              void runPostRemovalRefresh(targetDocumentId, notifyFilesChanged)
            } else if (mapped.code === 'import_in_progress') {
              void queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(targetDocumentId) })
            }
            return
          }
          setRemovalDialog({
            file,
            phase: 'check_error',
            text: mapped.text,
            retryable: mapped.retryable,
          })
          return
        }
        setRemovalDialog({
          file,
          phase: 'check_error',
          text: 'Could not check whether this file can be removed.',
          retryable: true,
        })
      } finally {
        if (precheckAbortControllerRef.current === controller) {
          precheckAbortControllerRef.current = null
        }
      }
    },
    [documentId, queryClient, runPostRemovalRefresh],
  )

  const handleRequestRemove = useCallback(
    (file: ViewerFile) => {
      if (removeDisabled) {
        return
      }
      void runRemovalPrecheck(file)
    },
    [removeDisabled, runRemovalPrecheck],
  )

  const handleRetryPrecheck = useCallback(() => {
    if (removalDialog?.phase !== 'check_error' || baseRemovalBlocked) {
      return
    }
    void runRemovalPrecheck(removalDialog.file)
  }, [baseRemovalBlocked, removalDialog, runRemovalPrecheck])

  const handleConfirmRemove = useCallback(async () => {
    if (removalDialog?.phase !== 'confirm' || removalDialog.submitting || baseRemovalBlocked) {
      return
    }
    const targetFile = removalDialog.file
    const targetDocumentId = documentId
    const notifyFilesChanged = onFilesChangedRef.current

    precheckAbortControllerRef.current?.abort()
    precheckAbortControllerRef.current = null

    setRemovalDialog((current) =>
      current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
        ? { ...current, submitting: true, error: null }
        : current,
    )

    try {
      // Once issued, do NOT tie DELETE to an unmount/dialog-switch AbortSignal so Phase 2
      // server cleanup and 3-surface post-removal reconciliation always finish cleanly.
      // Card 3 (W-D2): `cleanup_finished: false` intentionally shows nothing extra in the UI;
      // backend reports cleanup failures to Sentry.
      await removeDocumentFile(targetDocumentId, targetFile.file_id)
      if (mountedRef.current && activeDocumentIdRef.current === targetDocumentId) {
        setRemovalDialog((current) =>
          current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
            ? null
            : current,
        )
      }
      await runPostRemovalRefresh(targetDocumentId, notifyFilesChanged)
    } catch (error) {
      if (error instanceof DocumentFileRemovalError) {
        const mapped = fileRemovalHttpErrorText({
          httpStatus: error.httpStatus,
          code: error.code,
          sessionCount: error.sessionIds.length,
          fallbackText: 'Could not remove this file.',
        })
        if (mapped.code === 'file_not_in_paper') {
          void runPostRemovalRefresh(targetDocumentId, notifyFilesChanged)
        } else if (mapped.code === 'import_in_progress') {
          void queryClient.invalidateQueries({ queryKey: paperActiveJobsQueryKey(targetDocumentId) })
        }
        if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
          return
        }
        if (mapped.code !== null) {
          setRemovalDialog((current) =>
            current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
              ? {
                  file: targetFile,
                  phase: 'refused',
                  code: mapped.code,
                  text: mapped.text,
                }
              : current,
          )
          return
        }
        setRemovalDialog((current) =>
          current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
            ? { ...current, submitting: false, error: mapped }
            : current,
        )
        return
      }
      if (!mountedRef.current || activeDocumentIdRef.current !== targetDocumentId) {
        return
      }
      if (error instanceof AuthenticationError) {
        setRemovalDialog((current) =>
          current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
            ? {
                file: targetFile,
                phase: 'refused',
                code: 'authentication_required',
                text: 'Sign in again to remove files from this paper.',
              }
            : current,
        )
        return
      }
      setRemovalDialog((current) =>
        current?.phase === 'confirm' && current.file.file_id === targetFile.file_id
          ? {
              ...current,
              submitting: false,
              error: { text: 'Could not remove this file.', retryable: true, code: null },
            }
          : current,
      )
    }
  }, [baseRemovalBlocked, documentId, queryClient, removalDialog, runPostRemovalRefresh])

  const handleCloseRemovalDialog = useCallback(() => {
    if (removalDialog?.phase === 'confirm' && removalDialog.submitting) {
      return
    }
    precheckAbortControllerRef.current?.abort()
    precheckAbortControllerRef.current = null
    setRemovalDialog(null)
  }, [removalDialog])

  const handleDownloadFile = useCallback(async (file: ViewerFile) => {
    if (
      file.status !== 'ready'
      || file.download_url === null
      || !isDownloadableDisplayMode(file.display_mode)
    ) {
      return
    }
    if (downloadingFileIdsRef.current.has(file.file_id)) {
      return
    }

    const displayName = fileDisplayLabel(file)
    const expectedDownloadPath = `/api/weaviate/documents/${documentId}/files/${file.file_id}/download`
    let safeDownloadUrl: string
    try {
      safeDownloadUrl = normalizePdfViewerDocumentUrl(file.download_url, window.location.origin)
    } catch {
      setDownloadError(downloadFileFailedText(displayName))
      return
    }
    if (safeDownloadUrl !== expectedDownloadPath) {
      setDownloadError(downloadFileFailedText(displayName))
      return
    }

    const targetDocumentId = documentId
    const controller = new AbortController()
    downloadingFileIdsRef.current.add(file.file_id)
    downloadAbortControllersRef.current.set(file.file_id, controller)
    setDownloadError(null)
    setDownloadingFileIds((previous) => {
      const next = new Set(previous)
      next.add(file.file_id)
      return next
    })

    try {
      const response = await fetch(safeDownloadUrl, {
        method: 'GET',
        credentials: 'same-origin',
        signal: controller.signal,
      })
      if (
        controller.signal.aborted
        || !mountedRef.current
        || activeDocumentIdRef.current !== targetDocumentId
      ) {
        return
      }
      if (!response.ok) {
        if (response.status === 401) {
          setDownloadError(LIBRARY_DOWNLOAD_TEXT.signInToDownload)
        } else if (response.status === 404) {
          setDownloadError(downloadFileUnavailableText(displayName))
        } else {
          setDownloadError(downloadFileFailedText(displayName))
        }
        return
      }

      const blob = await response.blob()
      if (
        controller.signal.aborted
        || !mountedRef.current
        || activeDocumentIdRef.current !== targetDocumentId
      ) {
        return
      }

      const filename =
        parseAttachmentFilename(response.headers.get('Content-Disposition'))
        ?? fallbackDownloadFilename(file)
      const objectUrl = window.URL.createObjectURL(blob)
      let anchor: HTMLAnchorElement | null = null
      try {
        anchor = document.createElement('a')
        anchor.style.display = 'none'
        anchor.href = objectUrl
        anchor.download = filename
        document.body.appendChild(anchor)
        anchor.click()
      } finally {
        anchor?.remove()
        window.URL.revokeObjectURL(objectUrl)
      }
    } catch (error) {
      if (
        controller.signal.aborted
        || isAbortError(error)
        || !mountedRef.current
        || activeDocumentIdRef.current !== targetDocumentId
      ) {
        return
      }
      setDownloadError(downloadFileFailedText(displayName))
    } finally {
      if (downloadAbortControllersRef.current.get(file.file_id) === controller) {
        downloadAbortControllersRef.current.delete(file.file_id)
        downloadingFileIdsRef.current.delete(file.file_id)
        if (mountedRef.current) {
          setDownloadingFileIds((previous) => {
            if (!previous.has(file.file_id)) {
              return previous
            }
            const next = new Set(previous)
            next.delete(file.file_id)
            return next
          })
        }
      }
    }
  }, [documentId])

  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Box
        sx={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1,
          mb: 1,
        }}
      >
        <Typography variant="subtitle2">
          Files
        </Typography>
        {isPaperCompleted ? (
          <Button
            size="small"
            variant="outlined"
            startIcon={<UploadFileIcon fontSize="small" />}
            disabled={uploadDisabled}
            onClick={() => setUploadDialogOpen(true)}
            sx={{ whiteSpace: 'nowrap', flexShrink: 0 }}
          >
            Upload file
          </Button>
        ) : null}
      </Box>
      <Divider sx={{ mb: 2 }} />
      <Stack spacing={2}>
        {filesQuery.isPending ? (
          <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
            <CircularProgress size={14} />
            <Typography variant="body2">Loading this paper&apos;s files...</Typography>
          </Stack>
        ) : filesQuery.isError ? (
          <Alert
            severity="warning"
            action={(
              <Button size="small" color="inherit" onClick={() => void filesQuery.refetch()}>
                {TRY_AGAIN_BUTTON_TEXT}
              </Button>
            )}
          >
            Could not load this paper&apos;s files.
          </Alert>
        ) : (
          <Box component="ul" aria-label="Files in this paper" sx={{ m: 0, pl: 2.5 }}>
            {paperFiles.map((file) => (
              <PaperFileRow
                key={file.file_id}
                file={file}
                sizeBytes={activeSourceFileSizes.get(file.file_id) ?? null}
                showRemove={canShowRemoveForFile(file, paperFiles)}
                removeDisabled={removeDisabled}
                downloading={downloadingFileIds.has(file.file_id)}
                onDownload={(targetFile) => void handleDownloadFile(targetFile)}
                onRequestRemove={handleRequestRemove}
              />
            ))}
          </Box>
        )}
        {downloadError ? (
          <Alert severity="warning" onClose={() => setDownloadError(null)}>
            {downloadError}
          </Alert>
        ) : null}
        {needsNonProviderActiveJobs ? (
          <NonProviderActiveJobsPart
            key={documentId}
            documentId={documentId}
            open={open}
            pollIntervalMs={nonProviderPollIntervalMs}
            onBusyChange={setNonProviderPaperBusy}
            onActiveJobChange={handleNonProviderActiveJobChange}
          />
        ) : null}
        {showNonProviderUploadJobTracker ? (
          <UploadedSupplementJobTracker
            key={`upload-job-${documentId}`}
            documentId={documentId}
            open={open}
            acceptedUploadJob={activeAcceptedUploadJob}
            providerShortLabel={providerShortLabel ?? configuredProviderShortLabel}
            pollIntervalMs={effectivePollIntervalMs}
            onBusyChange={setManualUploadJobBusy}
            onTrackedJobChange={handleManualTrackedJobChange}
            refreshPaperSurfaces={refreshPaperSurfaces}
            onFilesChanged={onFilesChanged}
            removalResetSeq={removalResetSeq}
          />
        ) : null}
        {providerLabel ? (
          <ProviderFilesPart
            key={`${documentId}:${providerReferenceKey ?? ''}`}
            documentId={documentId}
            provider={providerLabel}
            providerShortLabel={providerShortLabel}
            providerReferenceKey={providerReferenceKey}
            processingStatus={processingStatus}
            open={open}
            onFilesChanged={onFilesChanged}
            pollIntervalMs={effectivePollIntervalMs}
            isRemovalBusy={isRemovalBusy}
            onAddBusyChange={setProviderPaperBusy}
            onUploadBlockedChange={setProviderUploadBlocked}
            onSourceFileSizesChange={handleSourceFileSizesChange}
            acceptedUploadJob={activeAcceptedUploadJob}
            refreshPaperSurfaces={refreshPaperSurfaces}
            removalResetSeq={removalResetSeq}
          />
        ) : (
          <UploadedPaperFilesNotice
            configuredProviderShortLabel={configuredProviderShortLabel}
            open={open}
          />
        )}
      </Stack>
      <UploadSupplementDialog
        open={uploadDialogOpen}
        documentId={documentId}
        documentTitle={documentTitle}
        onClose={() => setUploadDialogOpen(false)}
        onUploaded={handleSupplementUploaded}
      />
      <FileRemovalDialog
        state={removalDialog}
        actionDisabled={baseRemovalBlocked}
        onClose={handleCloseRemovalDialog}
        onRetryPrecheck={handleRetryPrecheck}
        onConfirm={() => void handleConfirmRemove()}
      />
    </Paper>
  )
}
