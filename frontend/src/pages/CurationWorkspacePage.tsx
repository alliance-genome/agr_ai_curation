import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link as RouterLink, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import FileDownloadOutlinedIcon from '@mui/icons-material/FileDownloadOutlined'
import KeyboardArrowDownRoundedIcon from '@mui/icons-material/KeyboardArrowDownRounded'
import MoreHorizRoundedIcon from '@mui/icons-material/MoreHorizRounded'
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import { tactileButtonSx, tactileIconButtonSx } from '@/components/common/buttonStyles'
import { MONO_FONT_FAMILY } from '@/theme'

import {
  buildCurationPDFViewerOwner,
  showPaperFilesInViewer,
} from '@/components/pdfViewer/pdfEvents'
import type { ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { usePersistentPdfWorkspaceLayout } from '@/components/pdfViewer/PersistentPdfWorkspaceLayout'
import { buildManualCandidateDraft } from '@/features/curation/entityTags/workspaceEntityTags'
import {
  buildHorizontalGridModel,
  HiddenRecordsPanel,
  InteractiveHorizontalCurationGrid,
  type HorizontalGridDensity,
  type HorizontalGridRow,
} from '@/features/curation/grid'
import {
  applyColumnSortAndFilters,
  columnSearchableText,
  pruneColumnFilters,
  pruneColumnSortState,
  type ColumnFiltersState,
  type ColumnSortState,
} from '@/features/curation/grid/gridColumnFilterSort'
import { stripScientificMarkup } from '@/features/curation/scientificMarkup'
import RetiredRecordsPanel from '@/features/curation/grid/RetiredRecordsPanel'
import RevalidationControls from '@/features/curation/grid/RevalidationControls'
import {
  buildCurationInventoryBackState,
  buildCurationQueueNavigationState,
  readCurationQueueNavigationState,
} from '@/features/curation/services/curationQueueNavigationService'
import {
  SubmissionPreviewDialog,
  WorkspaceDirectSubmitControls,
  supportsDirectSubmission,
} from '@/features/curation/submission'
import WorkspaceDownloadButtons, {
  useWorkspaceDownload,
} from '@/features/curation/submission/WorkspaceDownloadButtons'
import {
  bulkAcceptCurationCandidates,
  createManualCurationCandidate,
  executeCurationSubmission,
  fetchCurationWorkspace,
  findDocumentReference,
  linkDocumentReference,
  retryCurationSubmission,
  submitCurationCandidateDecision,
  unlinkDocumentReference,
} from '@/features/curation/services/curationWorkspaceService'
import AddManualObjectDialog, {
  type ManualObjectDraft,
} from '@/features/curation/workspace/AddManualObjectDialog'
import BenchmarkSnapshotDialog from '@/features/curation/workspace/BenchmarkSnapshotDialog'
import type {
  CurationCandidate,
  CurationBulkAcceptResponse,
  DomainEnvelopeValidationFindingProjection,
  CurationSubmissionPreviewResponse,
  CurationSubmissionRecord,
  CurationWorkspace,
  SubmissionMode,
} from '@/features/curation/types'
import {
  CurationWorkspaceProvider,
  useCurationWorkspaceAutosave,
  useCurationWorkspaceContext,
  useCurationWorkspaceHydration,
} from '@/features/curation/workspace/CurationWorkspaceContext'
import { CurationWorkspaceRuntimeProvider } from '@/features/curation/workspace/CurationWorkspaceRuntimeProvider'
import { resolveHydratedCandidateId } from '@/features/curation/workspace/useSessionHydration'
import DocumentReferenceControl, {
  type DocumentReferenceActions,
} from '@/features/curation/workspace/DocumentReferenceControl'
import {
  paperSourceFilesQueryKey,
  paperUploadOptionsQueryKey,
} from '@/components/weaviate/DocumentFilesSection'
import WorkspaceHeader from '@/features/curation/workspace/WorkspaceHeader'
import WorkspaceNoticeStrip, {
  type WorkspaceNoticeItem,
} from '@/features/curation/workspace/WorkspaceNoticeStrip'
import {
  extractPendingSupplementsFromExtractionResults,
  formatCurationPendingSupplementsWarning,
} from '@/features/documents/pendingSupplements'
import { usePaperFiles } from '@/features/documents/usePaperFiles'
import {
  broadcastDocumentReferenceChanged,
  dispatchDocumentsListInvalidated,
  fetchDocumentSourceProviderConfiguration,
  subscribeDocumentReferenceChanged,
} from '@/services/weaviate'
import { logger } from '@/services/logger'
import WorkspaceShell from '@/features/curation/workspace/WorkspaceShell'
import WorkspaceSessionNavigation from '@/features/curation/workspace/WorkspaceSessionNavigation'
import {
  curationWorkspaceEnvelopeReviewRowsQueryOptions,
  refreshCurationWorkspaceEnvelopeReviewRows,
  seedWorkspaceReviewRows,
} from '@/features/curation/workspace/envelopeReviewRowsQuery'
import {
  buildWorkspaceEnvelopeObjectReviewRows,
  envelopeValidationSummariesForProjection,
} from '@/features/curation/workspace/envelopeObjectReviewRows'
import {
  type PdfToFormEvidence,
  usePdfToFormLinking,
} from '@/features/curation/workspace/usePdfToFormLinking'
import { useWorkspaceReviewCompletion } from '@/features/curation/workspace/useWorkspaceReviewCompletion'
import WorkPaneToolbar, {
  type WorkPaneStatusCounts,
  type WorkPaneStatusFilter,
} from '@/features/curation/workspace/WorkPaneToolbar'
import {
  countValidatedPending,
  canAcceptPendingCandidate,
  isValidatedPendingCandidate,
} from '@/features/curation/workspace/workPaneToolbar'
import {
  buildWorkspaceExpectedEnvelopeRevisions,
  mergeDecisionsIntoWorkspace,
  mergeSubmissionExecutionIntoWorkspace,
  mergeSubmissionRetryIntoWorkspace,
  updateWorkspaceActiveCandidate,
} from '@/features/curation/workspace/workspaceState'
import { resolveProviderShortLabelFromMetadata } from '@/utils/documentSourcePresentation'
import {
  readWorkspace,
  recordConfirmedWorkspaceUpdate,
  withConfirmedWorkspaceUpdates,
} from '@/features/curation/workspace/workspaceReads'

const WORKSPACE_STALE_TIME_MS = 60_000
// Temporary curator-facing WIP gate. Set true to restore the existing SubmissionPreviewDialog path.
const SUBMISSION_PREVIEW_ENABLED = false

const KEYBOARD_SHORTCUT_ROWS: ReadonlyArray<{ keys: string; description: string }> = [
  { keys: 'j / ↓', description: 'Select next visible record' },
  { keys: 'k / ↑', description: 'Select previous visible record' },
  { keys: 'a', description: 'Accept active record (when eligible)' },
  { keys: 'r', description: 'Reject active record' },
  { keys: 'e', description: 'Toggle slide-over Inspector drawer' },
  { keys: '[', description: 'Show or hide the PDF viewer' },
  { keys: '/', description: 'Focus the record filter input' },
  { keys: 'Esc', description: 'Close the Inspector drawer' },
  { keys: '?', description: 'Show keyboard shortcuts' },
]

function queryErrorMessage(error: unknown): string | null {
  if (error === null || error === undefined) {
    return null
  }

  if (error instanceof Error) {
    return error.message
  }

  return String(error)
}

function findingAllowsCuratorOverride(
  finding: DomainEnvelopeValidationFindingProjection,
): boolean {
  const validationMetadata = finding.details.validation_metadata
  if (
    validationMetadata === null
    || typeof validationMetadata !== 'object'
    || Array.isArray(validationMetadata)
  ) {
    return false
  }
  const curatorOverride = (validationMetadata as Record<string, unknown>).curator_override
  return (
    curatorOverride !== null
    && typeof curatorOverride === 'object'
    && !Array.isArray(curatorOverride)
    && (curatorOverride as Record<string, unknown>).allowed === true
  )
}

function envelopeFindingRequiresAttention(
  finding: DomainEnvelopeValidationFindingProjection,
): boolean {
  return finding.finding_status === 'open'
    || (
      finding.finding_status === 'waived'
      && !findingAllowsCuratorOverride(finding)
    )
}

function findCandidate(
  candidates: CurationCandidate[],
  candidateId?: string | null,
): CurationCandidate | null {
  if (!candidateId) {
    return null
  }

  return candidates.find((candidate) => candidate.candidate_id === candidateId) ?? null
}

function selectEntityTemplateCandidate(
  candidates: CurationCandidate[],
  activeCandidateId: string | null,
): CurationCandidate | null {
  if (activeCandidateId) {
    const activeCandidate = candidates.find((candidate) => candidate.candidate_id === activeCandidateId)
    if (activeCandidate) {
      return activeCandidate
    }
  }

  return candidates[0] ?? null
}

function candidateHasBlockingValidation(candidate: CurationCandidate | undefined): boolean {
  if (!candidate) {
    return false
  }
  const validation = candidate.validation
  if (validation) {
    const blocking =
      validation.counts.ambiguous
      + validation.counts.not_found
      + validation.counts.invalid_format
      + validation.counts.conflict
      + validation.counts.unresolved
    if (blocking > 0 || validation.stale_field_keys.length > 0) {
      return true
    }
  }
  return (candidate.validation_summary_projections ?? []).some(
    (summary) => summary.open_finding_count > 0,
  )
}

function rowNeedsAttention(
  row: HorizontalGridRow,
  candidate: CurationCandidate | undefined,
): boolean {
  if (row.cells.some((cell) => (
    cell.hasField && (
      cell.state === 'needs-review'
      || cell.extractorComparison?.outcome === 'unresolved'
      || cell.overrideDisagreements.length > 0
    )
  ))) {
    return true
  }
  if (
    row.validation.openFindingCount > 0
    || row.validation.summaries.some((summary) => summary.findings.some(envelopeFindingRequiresAttention))
  ) {
    return true
  }
  return candidateHasBlockingValidation(candidate)
}

function rowMatchesSearch(row: HorizontalGridRow, normalizedQuery: string): boolean {
  if (!normalizedQuery) {
    return true
  }
  const haystackParts: string[] = [
    stripScientificMarkup(row.contextCell.value.identityLabel),
    row.contextCell.value.secondaryLabel ?? '',
    row.contextCell.value.rationale?.value ?? '',
  ]
  for (const cell of row.cells) {
    if (!cell.hasField) {
      continue
    }
    const searchable = columnSearchableText(row, cell.columnKey)
    if (searchable) {
      haystackParts.push(searchable)
    }
    haystackParts.push(cell.fieldPath)
    for (const detail of cell.resolutionDetails) {
      if (detail.mention) haystackParts.push(stripScientificMarkup(detail.mention))
      if (detail.display_text) haystackParts.push(stripScientificMarkup(detail.display_text))
      if (detail.lookup_result) haystackParts.push(stripScientificMarkup(detail.lookup_result))
    }
  }
  return haystackParts.join(' ').toLowerCase().includes(normalizedQuery)
}

function isEditableKeyboardTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false
  }
  const tagName = target.tagName
  if (tagName === 'INPUT' || tagName === 'TEXTAREA' || tagName === 'SELECT') {
    return true
  }
  return target.isContentEditable || Boolean(target.closest('[contenteditable="true"]'))
}

function CurationWorkspacePageContent({
  queueNavigationState,
  backHref,
  backState,
  loadingWorkspace,
}: {
  loadingWorkspace: boolean
  backHref: string
  backState?: unknown
  queueNavigationState: ReturnType<typeof readCurationQueueNavigationState>
}) {
  const theme = useTheme()
  const {
    activeCandidateId,
    candidates,
    setActiveCandidate,
    setWorkspace,
    workspace,
  } = useCurationWorkspaceContext()
  const queryClient = useQueryClient()
  const { focusGrid, isPdfVisible, showPdf } = usePersistentPdfWorkspaceLayout()
  const autosave = useCurationWorkspaceAutosave()
  const hydration = useCurationWorkspaceHydration()
  const runtimeWarning = autosave.warning ?? hydration.warning
  const workspaceDocument = workspace.session.document
  const workspaceDocumentId = workspaceDocument.document_id
  // The session object is replaced on autosave and submit; the paper's files are
  // compared by value so the viewer is sent the paper again only when they change.
  const workspaceDocumentFilesKey = JSON.stringify(workspaceDocument.files)
  const workspaceDocumentFiles = useMemo(
    () => JSON.parse(workspaceDocumentFilesKey) as ViewerFile[],
    [workspaceDocumentFilesKey],
  )
  const viewerOwnerToken = useMemo(
    () => buildCurationPDFViewerOwner(workspace.session.session_id),
    [workspace.session.session_id],
  )
  const evidenceByAnchorId = useMemo(
    () => candidates.reduce<Record<string, PdfToFormEvidence>>(
      (index, candidate) => {
        for (const evidence of candidate.evidence_anchors) {
          index[evidence.anchor_id] = {
            anchorId: evidence.anchor_id,
            candidateId: candidate.candidate_id,
            fieldPaths: evidence.field_keys,
          }
        }
        for (const projection of candidate.evidence_anchor_projections ?? []) {
          if (projection.field_path) {
            index[projection.anchor_id] = {
              anchorId: projection.anchor_id,
              candidateId: candidate.candidate_id,
              fieldPaths: [projection.field_path],
            }
          }
        }
        return index
      },
      {},
    ),
    [candidates],
  )
  const [revalidationDialogOpen, setRevalidationDialogOpen] = useState(false)
  const [manualObjectDialogOpen, setManualObjectDialogOpen] = useState(false)
  const [manualObjectCreating, setManualObjectCreating] = useState(false)
  const [manualObjectError, setManualObjectError] = useState<string | null>(null)
  const [submissionDialogOpen, setSubmissionDialogOpen] = useState(false)
  const [submissionDialogInitialMode, setSubmissionDialogInitialMode] = useState<SubmissionMode>('preview')
  const [submissionWipDialogOpen, setSubmissionWipDialogOpen] = useState(false)
  const [benchmarkSnapshotDialogOpen, setBenchmarkSnapshotDialogOpen] = useState(false)
  const [hiddenDialogOpen, setHiddenDialogOpen] = useState(false)
  const [retiredDialogOpen, setRetiredDialogOpen] = useState(false)
  const [shortcutsDialogOpen, setShortcutsDialogOpen] = useState(false)
  const [exportMenuAnchorEl, setExportMenuAnchorEl] = useState<HTMLElement | null>(null)
  const [moreMenuAnchorEl, setMoreMenuAnchorEl] = useState<HTMLElement | null>(null)
  const [tableError, setTableError] = useState<string | null>(null)
  const [exportError, setExportError] = useState<string | null>(null)
  const [submissionError, setSubmissionError] = useState<string | null>(null)
  const [retryingSubmission, setRetryingSubmission] = useState(false)
  const [decisionPending, setDecisionPending] = useState(false)
  const decisionInFlightRef = useRef(false)
  const headerRetryInFlightRef = useRef(false)
  const activeSessionIdRef = useRef(workspace.session.session_id)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])
  useEffect(() => {
    activeSessionIdRef.current = workspace.session.session_id
  }, [workspace.session.session_id])
  const [statusFilter, setStatusFilter] = useState<WorkPaneStatusFilter>('all')
  const [searchQuery, setSearchQuery] = useState('')
  const [density, setDensity] = useState<HorizontalGridDensity>('comfortable')
  const [showIdentifiers, setShowIdentifiers] = useState(true)
  const [pinnedColumnKeys, setPinnedColumnKeys] = useState<string[]>([])
  const [columnSortState, setColumnSortState] = useState<ColumnSortState | null>(null)
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>({})
  const [toggleInspectorSignal, setToggleInspectorSignal] = useState(0)
  const [rejectRequest, setRejectRequest] = useState<{ candidateId: string; nonce: number } | null>(null)
  const searchInputRef = useRef<HTMLInputElement | null>(null)
  const filteredRowIdsRef = useRef<Set<string>>(new Set())

  const ensureCandidateVisible = useCallback((targetCandidateId: string) => {
    if (!filteredRowIdsRef.current.has(targetCandidateId)) {
      setStatusFilter('all')
      setSearchQuery('')
      setColumnFilters({})
    }
  }, [])

  usePdfToFormLinking({
    activeCandidateId,
    candidates,
    documentId: workspaceDocumentId,
    evidenceByAnchorId,
    onEnsureCandidateVisible: ensureCandidateVisible,
    ownerToken: viewerOwnerToken,
    setActiveCandidate,
  })

  const candidatesById = useMemo(
    () => new Map(candidates.map((candidate) => [candidate.candidate_id, candidate])),
    [candidates],
  )

  const envelopeRowsQueryOptions = useMemo(
    () => curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace),
    [workspace],
  )
  const hasEnvelopeObjectRows = envelopeRowsQueryOptions.requests.length > 0
  const envelopeRowsQuery = useQuery({
    queryKey: envelopeRowsQueryOptions.queryKey,
    queryFn: envelopeRowsQueryOptions.queryFn,
    initialData: envelopeRowsQueryOptions.initialData,
    enabled: hasEnvelopeObjectRows && !loadingWorkspace,
    staleTime: Infinity,
  })
  const envelopeObjectRows = useMemo(
    () => buildWorkspaceEnvelopeObjectReviewRows({
      candidates,
      evidenceAnchorProjections: workspace.evidence_anchor_projections ?? [],
      reviewRowResponses: envelopeRowsQuery.data ?? [],
      validationSummaryProjections: workspace.validation_summary_projections ?? [],
    }),
    [
      candidates,
      envelopeRowsQuery.data,
      workspace.evidence_anchor_projections,
      workspace.validation_summary_projections,
    ],
  )
  const activeEnvelopeValidationSummaries = useMemo(
    () => {
      const activeCandidate = candidates.find(
        (candidate) => candidate.candidate_id === activeCandidateId,
      )
      return envelopeValidationSummariesForProjection(
        workspace.validation_summary_projections ?? [],
        activeCandidate?.projection_ref,
      )
    },
    [activeCandidateId, candidates, workspace.validation_summary_projections],
  )
  const expectedEnvelopeRevisions = useMemo(
    () => buildWorkspaceExpectedEnvelopeRevisions(candidates),
    [candidates],
  )
  const benchmarkEnvelopeOptions = useMemo(() => {
    const revisionsByEnvelopeId: Record<string, number> = { ...expectedEnvelopeRevisions }
    for (const hiddenRecord of workspace.hidden_records ?? []) {
      const envelopeId = hiddenRecord.envelope_id
      const revision = Number(hiddenRecord.envelope_revision)
      if (!envelopeId || !Number.isInteger(revision) || revision < 1) {
        continue
      }
      if (revisionsByEnvelopeId[envelopeId] === undefined) {
        revisionsByEnvelopeId[envelopeId] = revision
      } else if (!(envelopeId in expectedEnvelopeRevisions)) {
        revisionsByEnvelopeId[envelopeId] = Math.max(revisionsByEnvelopeId[envelopeId], revision)
      }
    }
    return Object.entries(revisionsByEnvelopeId)
      .map(([envelopeId, revision]) => ({ envelopeId, revision }))
      .sort((left, right) => left.envelopeId.localeCompare(right.envelopeId))
  }, [expectedEnvelopeRevisions, workspace.hidden_records])
  const hasUnsavedEnvelopeChanges = autosave.isDirty || candidates.some(
    (candidate) => candidate.draft.fields.some((field) => field.dirty),
  )
  const hasUnresolvedReviewRows = envelopeObjectRows.some((row) => row.reviewRow === null)
  const horizontalGridModel = useMemo(
    () => hasUnresolvedReviewRows
      ? null
      : buildHorizontalGridModel({
          candidates,
          envelopeReviewRows: envelopeObjectRows,
          workspaceLayout: workspace.session.workspace_layout ?? null,
        }),
    [candidates, envelopeObjectRows, hasUnresolvedReviewRows, workspace.session.workspace_layout],
  )
  const validatedPendingCount = useMemo(
    () => countValidatedPending(candidates),
    [candidates],
  )
  const openFindingCount = useMemo(() => {
    const summaries = [
      ...envelopeObjectRows.flatMap((row) => row.validationSummaries),
      ...candidates
        .filter((candidate) => !candidate.projection_ref)
        .flatMap((candidate) => candidate.validation_summary_projections ?? []),
    ]
    return summaries.reduce((count, summary) => count + summary.open_finding_count, 0)
  }, [candidates, envelopeObjectRows])
  const validationCounts = useMemo(() => candidates.reduce(
    (summary, candidate) => {
      const validation = candidate.validation
      if (validation) {
        summary.validated += validation.counts.validated
        summary.blocking += validation.counts.ambiguous
          + validation.counts.not_found
          + validation.counts.invalid_format
          + validation.counts.conflict
          + validation.counts.unresolved
        summary.stale += validation.stale_field_keys.length
      }
      return summary
    },
    {
      blocking: 0,
      openFindings: openFindingCount,
      stale: 0,
      validated: 0,
    },
  ), [candidates, openFindingCount])

  const statusCounts = useMemo<WorkPaneStatusCounts>(() => {
    if (horizontalGridModel) {
      let pending = 0
      let needsAttention = 0
      let accepted = 0
      let rejected = 0
      for (const row of horizontalGridModel.rows) {
        const candidate = candidatesById.get(row.candidateId)
        const status = row.contextCell.value.candidateStatus
        if (status === 'pending') pending += 1
        else if (status === 'accepted') accepted += 1
        else if (status === 'rejected') rejected += 1
        if (rowNeedsAttention(row, candidate)) {
          needsAttention += 1
        }
      }
      return {
        all: horizontalGridModel.rows.length,
        pending,
        needsAttention,
        accepted,
        rejected,
      }
    }
    return {
      all: candidates.length,
      pending: candidates.filter((c) => c.status === 'pending').length,
      needsAttention: candidates.filter((c) => candidateHasBlockingValidation(c)).length,
      accepted: candidates.filter((c) => c.status === 'accepted').length,
      rejected: candidates.filter((c) => c.status === 'rejected').length,
    }
  }, [candidates, candidatesById, horizontalGridModel])

  const normalizedSearch = searchQuery.trim().toLowerCase()
  const filteredGridModel = useMemo(() => {
    if (!horizontalGridModel) {
      return null
    }
    const filteredRows = horizontalGridModel.rows.filter((row) => {
      const candidate = candidatesById.get(row.candidateId)
      const status = row.contextCell.value.candidateStatus
      if (statusFilter === 'pending' && status !== 'pending') return false
      if (statusFilter === 'accepted' && status !== 'accepted') return false
      if (statusFilter === 'rejected' && status !== 'rejected') return false
      if (statusFilter === 'needs_attention' && !rowNeedsAttention(row, candidate)) return false
      return rowMatchesSearch(row, normalizedSearch)
    })
    return {
      columns: horizontalGridModel.columns,
      rows: filteredRows,
    }
  }, [candidatesById, horizontalGridModel, normalizedSearch, statusFilter])

  const validGridColumnKeys = useMemo(
    () => new Set((filteredGridModel?.columns ?? []).map((column) => column.key)),
    [filteredGridModel],
  )

  useEffect(() => {
    if (!filteredGridModel) {
      return
    }
    setColumnSortState((current) => pruneColumnSortState(current, validGridColumnKeys))
    setColumnFilters((current) => pruneColumnFilters(current, validGridColumnKeys))
  }, [filteredGridModel, validGridColumnKeys])

  const effectiveColumnSortState = useMemo(
    () => pruneColumnSortState(columnSortState, validGridColumnKeys),
    [columnSortState, validGridColumnKeys],
  )
  const effectiveColumnFilters = useMemo(
    () => pruneColumnFilters(columnFilters, validGridColumnKeys),
    [columnFilters, validGridColumnKeys],
  )

  const visibleGridRows = useMemo(
    () => applyColumnSortAndFilters(
      filteredGridModel?.rows ?? [],
      effectiveColumnSortState,
      effectiveColumnFilters,
    ),
    [effectiveColumnFilters, effectiveColumnSortState, filteredGridModel],
  )

  filteredRowIdsRef.current = useMemo(
    () => new Set(visibleGridRows.map((row) => row.candidateId)),
    [visibleGridRows],
  )

  const workspaceDownload = useWorkspaceDownload({
    sessionId: workspace.session.session_id,
    candidates,
    onErrorChange: setExportError,
  })

  const activePinnedColumnKeys = useMemo(() => {
    if (!horizontalGridModel) {
      return []
    }
    const fieldColumnKeys = new Set(
      horizontalGridModel.columns.filter((col) => col.kind === 'field').map((col) => col.key),
    )
    return pinnedColumnKeys.filter((key) => fieldColumnKeys.has(key))
  }, [horizontalGridModel, pinnedColumnKeys])

  const envelopeReviewRowsError = queryErrorMessage(envelopeRowsQuery.error)

  const handleSubmitPreview = useCallback(async (
    previewResponse: CurationSubmissionPreviewResponse,
  ): Promise<CurationSubmissionRecord> => {
    const hasConflictsBeforeFlush = autosave.hasConflictsNow()
    if (hasConflictsBeforeFlush) {
      throw new Error('Resolve conflicting edits before submitting.')
    }
    if (autosave.hasPendingEdits) {
      const saved = await autosave.flush()
      if (!saved) {
        const hasConflictsAfterFlush = autosave.hasConflictsNow()
        throw new Error(
          hasConflictsAfterFlush
            ? 'Resolve conflicting edits before submitting.'
            : 'Save your current edits before submitting.',
        )
      }
    }
    const submissionPayload = previewResponse.submission.payload
    if (!submissionPayload) {
      throw new Error(
        'Direct submission requires a preview payload. Refresh the submission preview and try again.',
      )
    }

    const requestSessionId = workspace.session.session_id
    const response = await executeCurationSubmission({
      session_id: requestSessionId,
      idempotency_key: previewResponse.submission.submission_id,
      preview_proof: previewResponse.preview_proof ?? null,
      target_key: previewResponse.submission.target_key,
      candidate_ids: submissionPayload.candidate_ids,
      mode: 'direct_submit',
      expected_envelope_revisions: expectedEnvelopeRevisions,
    })

    if (mountedRef.current && activeSessionIdRef.current === requestSessionId) {
      setSubmissionError(null)
    }
    setWorkspace((currentWorkspace) => (
      currentWorkspace.session.session_id === requestSessionId
        ? mergeSubmissionExecutionIntoWorkspace(currentWorkspace, response)
        : currentWorkspace
    ))
    return response.submission
  }, [autosave, expectedEnvelopeRevisions, setWorkspace, workspace.session.session_id])

  const handleRetrySubmission = useCallback(async (
    submission: CurationSubmissionRecord,
  ): Promise<CurationSubmissionRecord> => {
    const hasConflictsBeforeFlush = autosave.hasConflictsNow()
    if (hasConflictsBeforeFlush) {
      throw new Error('Resolve conflicting edits before retrying submission.')
    }
    if (autosave.hasPendingEdits) {
      const saved = await autosave.flush()
      if (!saved) {
        const hasConflictsAfterFlush = autosave.hasConflictsNow()
        throw new Error(
          hasConflictsAfterFlush
            ? 'Resolve conflicting edits before retrying submission.'
            : 'Save your current edits before retrying submission.',
        )
      }
    }
    const requestSessionId = workspace.session.session_id
    const response = await retryCurationSubmission(
      requestSessionId,
      {
        submission_id: submission.submission_id,
        ...(Object.keys(expectedEnvelopeRevisions).length > 0
          ? { expected_envelope_revisions: expectedEnvelopeRevisions }
          : {}),
      },
    )

    setWorkspace((currentWorkspace) => (
      currentWorkspace.session.session_id === requestSessionId
        ? mergeSubmissionRetryIntoWorkspace(currentWorkspace, response)
        : currentWorkspace
    ))
    return response.submission
  }, [autosave, expectedEnvelopeRevisions, setWorkspace, workspace.session.session_id])

  const handleHeaderRetrySubmission = useCallback(async (
    submission: CurationSubmissionRecord,
  ) => {
    if (headerRetryInFlightRef.current) {
      return
    }
    const requestSessionId = workspace.session.session_id
    headerRetryInFlightRef.current = true
    setSubmissionError(null)
    setRetryingSubmission(true)
    try {
      const nextSubmission = await handleRetrySubmission(submission)
      if (!mountedRef.current || activeSessionIdRef.current !== requestSessionId) {
        return
      }
      if (nextSubmission.status === 'accepted' || nextSubmission.status === 'queued') {
        setSubmissionError(null)
      } else if (nextSubmission.response_message) {
        setSubmissionError(nextSubmission.response_message)
      } else if (nextSubmission.validation_errors.length > 0) {
        setSubmissionError(nextSubmission.validation_errors[0])
      }
    } catch (error) {
      if (mountedRef.current && activeSessionIdRef.current === requestSessionId) {
        setSubmissionError(
          error instanceof Error ? error.message : 'Unable to retry this submission.',
        )
      }
    } finally {
      headerRetryInFlightRef.current = false
      if (mountedRef.current && activeSessionIdRef.current === requestSessionId) {
        setRetryingSubmission(false)
      }
    }
  }, [handleRetrySubmission, workspace.session.session_id])

  const handleOpenSubmissionDialog = useCallback(async (mode: SubmissionMode) => {
    setSubmissionError(null)
    if (autosave.hasPendingEdits || autosave.hasConflictsNow()) {
      const saved = await autosave.flush()
      if (!saved) {
        if (mountedRef.current) {
          const hasConflictsNow = autosave.hasConflictsNow()
          setSubmissionError(
            hasConflictsNow
              ? 'Resolve conflicting edits before submitting.'
              : 'Save your current edits before submitting.',
          )
        }
        return
      }
    }
    if (!mountedRef.current) {
      return
    }
    setSubmissionDialogInitialMode(mode)
    setSubmissionDialogOpen(true)
  }, [autosave])

  const handleOpenDirectSubmit = useCallback(async () => {
    await handleOpenSubmissionDialog('direct_submit')
  }, [handleOpenSubmissionDialog])

  useEffect(() => {
    if (!hydration.isHydrated || !workspaceDocumentId) {
      return
    }
    showPaperFilesInViewer(
      workspaceDocumentId,
      workspaceDocumentFiles,
      hydration.restoredScrollPosition === null
        ? { ownerToken: viewerOwnerToken }
        : {
            ownerToken: viewerOwnerToken,
            viewerState: {
              scrollPosition: hydration.restoredScrollPosition,
            },
          },
    )
  }, [
    hydration.isHydrated,
    hydration.restoredScrollPosition,
    workspaceDocumentFiles,
    workspaceDocumentId,
    viewerOwnerToken,
  ])

  const pendingEdits = useRef(autosave.hasPendingEdits)
  pendingEdits.current = autosave.hasPendingEdits
  useLayoutEffect(() => {
    // A reopen started before the edit must not seed rows or replace the local draft.
    if (loadingWorkspace && autosave.hasPendingEdits) {
      void queryClient.cancelQueries({ queryKey: ['curation-workspace', workspace.session.session_id], exact: true })
    }
  }, [autosave.hasPendingEdits, loadingWorkspace, queryClient, workspace.session.session_id])

  const refreshSequence = useRef(0)
  const applyWorkspaceRefresh = useCallback(async (preferredActiveCandidateId: string | null, signal?: AbortSignal) => {
    if (signal?.aborted || !mountedRef.current) return false
    const sessionId = workspace.session.session_id
    const sequence = ++refreshSequence.current
    const isCurrent = () => mountedRef.current && activeSessionIdRef.current === sessionId
      && sequence === refreshSequence.current && !signal?.aborted
    const nextWorkspace = await readWorkspace(sessionId, { signal })
    if (!isCurrent()) return false
    if (nextWorkspace.session.session_id !== sessionId) {
      throw new Error('The refreshed workspace belongs to a different session.')
    }
    // A curator can start another edit or hit a conflict after the save guard passed.
    if (pendingEdits.current || autosave.hasConflictsNow()) {
      throw new Error(
        autosave.hasConflictsNow()
          ? 'Resolve conflicting edits before refreshing the workspace.'
          : 'Save your current edits before refreshing the workspace.',
      )
    }

    // A cached workspace may still be reloading in the background.
    void queryClient.cancelQueries({ queryKey: ['curation-workspace', sessionId], exact: true })
    const nextActiveCandidateId = resolveHydratedCandidateId(
      nextWorkspace,
      preferredActiveCandidateId,
    )
    setWorkspace(
      updateWorkspaceActiveCandidate(nextWorkspace, nextActiveCandidateId),
    )
    if (preferredActiveCandidateId && nextActiveCandidateId !== preferredActiveCandidateId) {
      setActiveCandidate(nextActiveCandidateId, { replace: true })
    }

    await refreshCurationWorkspaceEnvelopeReviewRows(queryClient, nextWorkspace)
    return isCurrent() && nextActiveCandidateId === preferredActiveCandidateId
  }, [autosave, queryClient, setActiveCandidate, setWorkspace, workspace.session.session_id])

  const refreshAfterReview = useCallback(async (signal?: AbortSignal) => {
    const getGuardMessage = () =>
      autosave.hasConflictsNow()
        ? 'Resolve conflicting edits before refreshing the completed validation.'
        : 'Save your current edits before refreshing the completed validation.'
    if (!await autosave.flush()) throw new Error(getGuardMessage())
    await applyWorkspaceRefresh(activeCandidateId, signal)
  }, [autosave, activeCandidateId, applyWorkspaceRefresh])

  const [referenceChangeCount, setReferenceChangeCount] = useState(0)
  const referenceSyncSeqRef = useRef(0)
  const appliedReferenceSyncSeqRef = useRef(0)
  const latestSessionRef = useRef({
    sessionId: workspace.session.session_id,
    version: workspace.session.session_version,
  })
  if (latestSessionRef.current.sessionId !== workspace.session.session_id) {
    latestSessionRef.current = {
      sessionId: workspace.session.session_id,
      version: workspace.session.session_version,
    }
    appliedReferenceSyncSeqRef.current = referenceSyncSeqRef.current
  } else {
    latestSessionRef.current.version = Math.max(
      latestSessionRef.current.version,
      workspace.session.session_version,
    )
  }

  const isStaleReferenceSnapshot = useCallback((
    requestSessionId: string,
    seq: number,
    refreshedVersion: number,
  ): boolean => {
    if (latestSessionRef.current.sessionId !== requestSessionId) {
      return true
    }
    if (refreshedVersion < latestSessionRef.current.version) {
      return true
    }
    if (refreshedVersion > latestSessionRef.current.version) {
      return false
    }
    return seq < appliedReferenceSyncSeqRef.current
  }, [])

  const recordAppliedReferenceSnapshot = useCallback((seq: number, refreshedVersion: number) => {
    if (refreshedVersion > latestSessionRef.current.version) {
      latestSessionRef.current.version = refreshedVersion
      appliedReferenceSyncSeqRef.current = seq
    } else {
      appliedReferenceSyncSeqRef.current = Math.max(appliedReferenceSyncSeqRef.current, seq)
    }
  }, [])

  const documentReferenceActions = useMemo<DocumentReferenceActions>(() => ({
    find: (identifier) => findDocumentReference(workspace.session.session_id, identifier),
    link: (identifier) => linkDocumentReference(workspace.session.session_id, identifier),
    unlink: () => unlinkDocumentReference(workspace.session.session_id),
    refreshProviderSupplementCount: async () => {
      const requestSessionId = workspace.session.session_id
      const seq = ++referenceSyncSeqRef.current
      const refreshed = await fetchCurationWorkspace(requestSessionId)
      if (isStaleReferenceSnapshot(requestSessionId, seq, refreshed.session.session_version)) {
        return undefined
      }
      recordAppliedReferenceSnapshot(seq, refreshed.session.session_version)
      const refreshedDoc = refreshed.session.document
      const freshCount = refreshedDoc.provider_supplement_count ?? 0
      // Merge refreshed document reference fields + supplement count and monotonic session_version
      // so in-flight drafts are preserved while any relink/unlink made elsewhere is reflected before confirming.
      setWorkspace((current) => {
        if (refreshed.session.session_version < current.session.session_version) {
          return current
        }
        return {
          ...current,
          session: {
            ...current.session,
            session_version: Math.max(
              current.session.session_version,
              refreshed.session.session_version,
            ),
            document: {
              ...current.session.document,
              pmid: refreshedDoc.pmid,
              doi: refreshedDoc.doi,
              citation_label: refreshedDoc.citation_label,
              reference_curie: refreshedDoc.reference_curie,
              reference_source: refreshedDoc.reference_source,
              reference_title: refreshedDoc.reference_title,
              provider_supplement_count: freshCount,
            },
          },
        }
      })
      if (
        (refreshedDoc.reference_curie ?? null) !== (workspaceDocument.reference_curie ?? null)
        || (refreshedDoc.reference_source ?? null) !== (workspaceDocument.reference_source ?? null)
      ) {
        void queryClient.invalidateQueries({ queryKey: ['documents'] })
        void queryClient.invalidateQueries({ queryKey: ['document', workspaceDocument.document_id] })
        void queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(workspaceDocument.document_id) })
        void queryClient
          .cancelQueries({ queryKey: paperSourceFilesQueryKey(workspaceDocument.document_id) })
          .then(() => {
            queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(workspaceDocument.document_id) })
          })
      }
      return freshCount
    },
  }), [
    isStaleReferenceSnapshot,
    queryClient,
    recordAppliedReferenceSnapshot,
    setWorkspace,
    workspace.session.session_id,
    workspaceDocument.document_id,
    workspaceDocument.reference_curie,
    workspaceDocument.reference_source,
  ])

  const [referenceSyncWarning, setReferenceSyncWarning] = useState<string | null>(null)

  const handleDocumentReferenceChanged = useCallback(async () => {
    setReferenceSyncWarning(null)
    dispatchDocumentsListInvalidated()
    broadcastDocumentReferenceChanged(workspaceDocument.document_id)
    const invalidationsPromise = Promise.all([
      queryClient.invalidateQueries({ queryKey: ['documents'] }),
      queryClient.invalidateQueries({ queryKey: ['document', workspaceDocument.document_id] }),
      queryClient.invalidateQueries({
        queryKey: ['curation-workspace'],
        predicate: (query) => query.queryKey[1] !== workspace.session.session_id,
      }),
      queryClient.invalidateQueries({ queryKey: ['curation-session-list'] }),
      queryClient.invalidateQueries({ queryKey: ['curation-flow-run-sessions'] }),
      queryClient.invalidateQueries({ queryKey: ['curation-next-session'] }),
      queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(workspaceDocument.document_id) }),
      queryClient
        .cancelQueries({ queryKey: paperSourceFilesQueryKey(workspaceDocument.document_id) })
        .then(() => {
          queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(workspaceDocument.document_id) })
        }),
    ])
    const results = await Promise.allSettled([
      invalidationsPromise,
      refreshAfterReview(),
    ])
    const rejected = results.find(
      (result): result is PromiseRejectedResult => result.status === 'rejected',
    )
    if (rejected) {
      throw rejected.reason
    }
  }, [queryClient, refreshAfterReview, workspace.session.session_id, workspaceDocument.document_id])

  useEffect(() => {
    setReferenceSyncWarning(null)
    let active = true
    const currentSessionId = workspace.session.session_id
    const currentDocumentId = workspaceDocument.document_id

    const unsubscribe = subscribeDocumentReferenceChanged((changedDocumentId) => {
      void queryClient.invalidateQueries({ queryKey: ['documents'] })
      void queryClient.invalidateQueries({ queryKey: ['document', changedDocumentId] })
      void queryClient.invalidateQueries({ queryKey: paperUploadOptionsQueryKey(changedDocumentId) })
      void queryClient
        .cancelQueries({ queryKey: paperSourceFilesQueryKey(changedDocumentId) })
        .then(() => {
          queryClient.removeQueries({ queryKey: paperSourceFilesQueryKey(changedDocumentId) })
        })
      void queryClient.invalidateQueries({ queryKey: ['curation-session-list'] })
      void queryClient.invalidateQueries({ queryKey: ['curation-flow-run-sessions'] })
      void queryClient.invalidateQueries({ queryKey: ['curation-next-session'] })
      void queryClient.invalidateQueries({
        queryKey: ['curation-workspace'],
        predicate: (query) => query.queryKey[1] !== currentSessionId,
      })
      if (changedDocumentId !== currentDocumentId) {
        return
      }
      // Invalidate confirmation immediately, even if refreshing the workspace fails.
      setReferenceChangeCount((count) => count + 1)
      // Fetch fresh session metadata and merge only document reference fields plus monotonic
      // session_version so pending or in-flight candidate edits and drafts are never overwritten.
      const seq = ++referenceSyncSeqRef.current
      void fetchCurationWorkspace(currentSessionId)
        .then((refreshed) => {
          if (!active) {
            return
          }
          if (isStaleReferenceSnapshot(currentSessionId, seq, refreshed.session.session_version)) {
            return
          }
          recordAppliedReferenceSnapshot(seq, refreshed.session.session_version)
          setReferenceSyncWarning(null)
          const refreshedDoc = refreshed.session.document
          setWorkspace((current) => {
            if (refreshed.session.session_version < current.session.session_version) {
              return current
            }
            return {
              ...current,
              session: {
                ...current.session,
                session_version: Math.max(
                  current.session.session_version,
                  refreshed.session.session_version,
                ),
                document: {
                  ...current.session.document,
                  pmid: refreshedDoc.pmid,
                  doi: refreshedDoc.doi,
                  citation_label: refreshedDoc.citation_label,
                  reference_curie: refreshedDoc.reference_curie,
                  reference_source: refreshedDoc.reference_source,
                  reference_title: refreshedDoc.reference_title,
                  provider_supplement_count: refreshedDoc.provider_supplement_count,
                },
              },
            }
          })
        })
        .catch((error: unknown) => {
          logger.warn('Failed to refresh document reference after cross-tab update', {
            component: 'curation-workspace-page',
            action: 'crossTabReferenceSync',
            sessionId: currentSessionId,
            metadata: {
              documentId: currentDocumentId,
              error: error instanceof Error ? error.message : String(error),
            },
          })
          if (active) {
            setReferenceSyncWarning(
              "This paper's reference changed elsewhere, and the screen could not refresh. Reload this page.",
            )
          }
        })
    })
    return () => {
      active = false
      unsubscribe()
    }
  }, [
    isStaleReferenceSnapshot,
    queryClient,
    recordAppliedReferenceSnapshot,
    setWorkspace,
    workspace.session.session_id,
    workspaceDocument.document_id,
  ])

  const documentSourceQuery = useQuery({
    queryKey: ['document-source-provider'],
    queryFn: fetchDocumentSourceProviderConfiguration,
    retry: false,
    staleTime: Infinity,
  })
  const backgroundReviewError = useWorkspaceReviewCompletion(workspace.session.session_id, refreshAfterReview)

  const applyConfirmedDecision = useCallback((response: CurationBulkAcceptResponse) => {
    const apply = (current: CurationWorkspace) => mergeDecisionsIntoWorkspace(current, response)
    recordConfirmedWorkspaceUpdate(response.session.session_id, apply)
    setWorkspace(apply)
  }, [setWorkspace])

  const handleDecision = useCallback(async (
    candidateId: string,
    action: 'accept' | 'reject',
    reason?: string | null,
  ): Promise<boolean> => {
    if (decisionInFlightRef.current) {
      return false
    }
    decisionInFlightRef.current = true
    setTableError(null)
    setDecisionPending(true)
    try {
      if (!await autosave.flush()) {
        throw new Error('Unable to save the current draft before updating this entity.')
      }
      if (!mountedRef.current) {
        return false
      }
      if (action === 'accept') {
        const freshWorkspace = queryClient.getQueryData<CurationWorkspace>([
          'curation-workspace',
          workspace.session.session_id,
        ])
        const freshCandidate = freshWorkspace?.candidates.find(
          (item) => item.candidate_id === candidateId,
        )
        if (!freshCandidate || !canAcceptPendingCandidate(freshCandidate)) {
          throw new Error(
            'This record changed after saving and cannot be accepted until validation issues are resolved.',
          )
        }
      }
      const trimmedReason = typeof reason === 'string' ? reason.trim() : ''
      const response = await submitCurationCandidateDecision({
        session_id: workspace.session.session_id,
        candidate_id: candidateId,
        action,
        ...(trimmedReason ? { reason: trimmedReason } : {}),
        advance_queue: false,
      })
      applyConfirmedDecision({
        candidates: [response.candidate],
        entity_tags: response.entity_tag ? [response.entity_tag] : [],
        session: response.session,
        action_log: [response.action_log_entry],
      })
      return true
    } catch (error) {
      if (mountedRef.current) {
        setTableError(error instanceof Error ? error.message : `Unable to ${action} this entity.`)
      }
      return false
    } finally {
      decisionInFlightRef.current = false
      if (mountedRef.current) {
        setDecisionPending(false)
      }
    }
  }, [applyConfirmedDecision, autosave, queryClient, workspace.session.session_id])

  const handleAcceptAllValidated = async () => {
    if (decisionInFlightRef.current) return
    const selectedIds = new Set(candidates.filter(isValidatedPendingCandidate).map((item) => item.candidate_id))
    if (!selectedIds.size) return
    decisionInFlightRef.current = true
    setTableError(null)
    setDecisionPending(true)
    try {
      const confirmed = await withConfirmedWorkspaceUpdates(workspace.session.session_id, async () => {
        if (!await autosave.flush()) {
          throw new Error('Unable to save the current draft before updating these entities.')
        }
        return workspace
      })
      const current = queryClient.getQueryData<CurationWorkspace>(['curation-workspace', workspace.session.session_id])
      const eligibleIds = new Set(current?.candidates.filter(isValidatedPendingCandidate).map((item) => item.candidate_id))
      for (const id of selectedIds) {
        if (!eligibleIds.has(id)) {
          throw new Error(`The selected record ${id} changed. Review the validated records before accepting them.`)
        }
      }
      const selected = confirmed.candidates.filter((candidate) => selectedIds.has(candidate.candidate_id))
      const response = await bulkAcceptCurationCandidates(
        workspace.session.session_id,
        Object.fromEntries(selected.map((candidate) => [candidate.candidate_id, candidate.updated_at])),
      )
      applyConfirmedDecision(response)
    } catch (error) {
      setTableError(error instanceof Error ? error.message : 'Unable to accept all validated entities.')
    } finally {
      decisionInFlightRef.current = false
      setDecisionPending(false)
    }
  }

  const handleCreateManualObject = useCallback(async (tag: ManualObjectDraft) => {
    setManualObjectCreating(true)
    setManualObjectError(null)
    setTableError(null)

    let created = false
    try {
      if (!await autosave.flush()) {
        throw new Error('Save your current edits before adding an object.')
      }
      if (!mountedRef.current) return
      const templateCandidate = selectEntityTemplateCandidate(candidates, activeCandidateId)
      if (!templateCandidate) {
        throw new Error('Unable to add an entity because this workspace has no candidate template to clone.')
      }
      const draft = buildManualCandidateDraft(templateCandidate, tag, new Date().toISOString())

      const response = await createManualCurationCandidate({
        session_id: workspace.session.session_id,
        agent_revision_id: templateCandidate.execution_receipt?.agent_revision_id,
        adapter_key: templateCandidate.adapter_key,
        source: 'manual',
        display_label: tag.entity_name.trim(),
        draft,
        evidence_anchors: [],
      })
      created = true
      if (await applyWorkspaceRefresh(response.candidate.candidate_id)) {
        setActiveCandidate(response.candidate.candidate_id)
      }
    } catch (error) {
      if (created) {
        const detail = error instanceof Error ? ` (${error.message})` : ''
        setTableError(`The object was created, but the workspace could not refresh${detail}. Reload to see it.`)
      } else {
        setManualObjectError(error instanceof Error ? error.message : 'Unable to add this object.')
      }
    } finally {
      if (created) setManualObjectDialogOpen(false)
      setManualObjectCreating(false)
    }
  }, [activeCandidateId, autosave, candidates, applyWorkspaceRefresh, setActiveCandidate, workspace.session.session_id])

  const canAcceptCandidateById = useCallback((candidateId: string) => {
    const candidate = candidatesById.get(candidateId)
    return candidate ? canAcceptPendingCandidate(candidate) : false
  }, [candidatesById])

  // Keyboard triage shortcuts (j/k, ArrowDown/ArrowUp, a, r, e, [, /, ?)
  useEffect(() => {
    const hasBlockingModalOpen =
      revalidationDialogOpen
      || manualObjectDialogOpen
      || submissionDialogOpen
      || submissionWipDialogOpen
      || benchmarkSnapshotDialogOpen
      || hiddenDialogOpen
      || retiredDialogOpen
      || shortcutsDialogOpen
      || Boolean(exportMenuAnchorEl)
      || Boolean(moreMenuAnchorEl)

    const scrollRowIntoView = (candidateId: string) => {
      const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(candidateId)
        : candidateId.replace(/["\\]/g, '\\$&')
      document.querySelector(`tr[data-candidate-id="${escaped}"]`)?.scrollIntoView?.({
        block: 'nearest',
      })
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) {
        return
      }
      if (hasBlockingModalOpen || isEditableKeyboardTarget(event.target)) {
        return
      }
      if (
        document.querySelector(
          '[role="dialog"]:not([data-testid="horizontal-grid-evidence-popover"]), [role="menu"], [role="listbox"]',
        )
      ) {
        return
      }

      const visibleRows = visibleGridRows

      if (event.key === 'j' || event.key === 'ArrowDown') {
        if (visibleRows.length === 0) return
        event.preventDefault()
        const currentIndex = visibleRows.findIndex((row) => row.candidateId === activeCandidateId)
        const nextIndex = currentIndex < 0
          ? 0
          : Math.min(visibleRows.length - 1, currentIndex + 1)
        const nextRow = visibleRows[nextIndex]
        if (nextRow) {
          if (nextRow.candidateId !== activeCandidateId) {
            setActiveCandidate(nextRow.candidateId)
          }
          scrollRowIntoView(nextRow.candidateId)
        }
        return
      }

      if (event.key === 'k' || event.key === 'ArrowUp') {
        if (visibleRows.length === 0) return
        event.preventDefault()
        const currentIndex = visibleRows.findIndex((row) => row.candidateId === activeCandidateId)
        const prevIndex = currentIndex <= 0 ? 0 : currentIndex - 1
        const prevRow = visibleRows[prevIndex]
        if (prevRow) {
          if (prevRow.candidateId !== activeCandidateId) {
            setActiveCandidate(prevRow.candidateId)
          }
          scrollRowIntoView(prevRow.candidateId)
        }
        return
      }

      if (event.key === 'a') {
        const activeVisibleRow = visibleRows.find((row) => row.candidateId === activeCandidateId)
        if (!activeVisibleRow || decisionPending || !canAcceptCandidateById(activeVisibleRow.candidateId)) {
          return
        }
        event.preventDefault()
        void handleDecision(activeVisibleRow.candidateId, 'accept')
        return
      }

      if (event.key === 'r') {
        const activeVisibleRow = visibleRows.find((row) => row.candidateId === activeCandidateId)
        if (!activeVisibleRow || decisionPending) {
          return
        }
        const candidate = candidatesById.get(activeVisibleRow.candidateId)
        if (!candidate || candidate.status === 'rejected') {
          return
        }
        event.preventDefault()
        setRejectRequest((current) => ({
          candidateId: activeVisibleRow.candidateId,
          nonce: (current?.nonce ?? 0) + 1,
        }))
        return
      }

      if (event.key === 'e') {
        if (visibleRows.length === 0) return
        event.preventDefault()
        setToggleInspectorSignal((current) => current + 1)
        return
      }

      if (event.key === '[') {
        event.preventDefault()
        if (isPdfVisible) {
          focusGrid()
        } else {
          showPdf()
        }
        return
      }

      if (event.key === '/') {
        event.preventDefault()
        searchInputRef.current?.focus()
        return
      }

      if (event.key === '?') {
        event.preventDefault()
        setShortcutsDialogOpen(true)
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [
    activeCandidateId,
    benchmarkSnapshotDialogOpen,
    canAcceptCandidateById,
    candidatesById,
    decisionPending,
    exportMenuAnchorEl,
    visibleGridRows,
    focusGrid,
    handleDecision,
    hiddenDialogOpen,
    isPdfVisible,
    manualObjectDialogOpen,
    moreMenuAnchorEl,
    retiredDialogOpen,
    revalidationDialogOpen,
    setActiveCandidate,
    shortcutsDialogOpen,
    showPdf,
    submissionDialogOpen,
    submissionWipDialogOpen,
  ])

  const initialPendingSupplements = workspace.session.document.pending_supplements ?? []
  const polledPaperFiles = usePaperFiles(workspace.session.document.document_id, {
    hasKnownPendingSupplements: initialPendingSupplements.length > 0,
  })
  const livePendingSupplements = polledPaperFiles.hasFreshData
    ? polledPaperFiles.pendingSupplements
    : initialPendingSupplements
  const extractionPendingSupplements = useMemo(
    () => (
      workspace.session.extraction_pending_supplements !== undefined
        ? workspace.session.extraction_pending_supplements
        : extractPendingSupplementsFromExtractionResults(workspace.session.extraction_results)
    ),
    [workspace.session.extraction_pending_supplements, workspace.session.extraction_results],
  )
  const pendingSupplementsWarning = useMemo(
    () => formatCurationPendingSupplementsWarning(
      livePendingSupplements,
      extractionPendingSupplements,
    ),
    [extractionPendingSupplements, livePendingSupplements],
  )

  // Consolidate all workspace alert sources into a single compact notice strip.
  const notices = useMemo<WorkspaceNoticeItem[]>(() => {
    const items: WorkspaceNoticeItem[] = []
    if (pendingSupplementsWarning) {
      items.push({
        id: 'pending-supplements-warning',
        severity: 'warning',
        label: 'Supplements',
        message: pendingSupplementsWarning,
      })
    }
    if (runtimeWarning) {
      items.push({ id: 'runtime-warning', severity: 'warning', message: runtimeWarning })
    }
    if (referenceSyncWarning) {
      items.push({ id: 'reference-sync-warning', severity: 'warning', message: referenceSyncWarning })
    }
    if (backgroundReviewError) {
      items.push({ id: 'background-review-error', severity: 'error', message: backgroundReviewError })
    }
    if (tableError) {
      items.push({ id: 'table-error', severity: 'error', message: tableError })
    }
    if (exportError) {
      items.push({ id: 'export-error', severity: 'error', message: exportError })
    }
    if (submissionError) {
      items.push({
        id: 'submission-error',
        severity: workspace.session.latest_submission?.status === 'pending' ? 'warning' : 'error',
        message: submissionError,
      })
    }
    if (envelopeReviewRowsError) {
      items.push({ id: 'envelope-rows-error', severity: 'error', message: envelopeReviewRowsError })
    }
    for (const summary of activeEnvelopeValidationSummaries) {
      if (summary.findings.some(envelopeFindingRequiresAttention)) {
        items.push({
          id: `envelope-summary-${summary.summary_id}`,
          severity: summary.highest_severity === 'blocker' ? 'error' : 'warning',
          label: 'Envelope-level validation',
          message: `${summary.messages.join(' ')} All objects from this envelope are affected.`,
          detailNote: 'Validation details are read-only in this preview.',
        })
      }
    }
    if (!horizontalGridModel && !envelopeRowsQuery.isPending && !envelopeReviewRowsError) {
      items.push({
        id: 'missing-review-fields',
        severity: 'error',
        message: 'Review fields are unavailable for one or more objects.',
      })
    }
    return items
  }, [
    activeEnvelopeValidationSummaries,
    backgroundReviewError,
    envelopeReviewRowsError,
    envelopeRowsQuery.isPending,
    exportError,
    horizontalGridModel,
    pendingSupplementsWarning,
    referenceSyncWarning,
    runtimeWarning,
    submissionError,
    tableError,
    workspace.session.latest_submission?.status,
  ])

  const hiddenRecords = workspace.hidden_records ?? []
  const hiddenCount = Math.max(
    hiddenRecords.length,
    workspace.session.progress.hidden_candidates ?? 0,
  )
  const retiredRecords = workspace.retired_records ?? []
  const hasDownloadFormats = Boolean(
    workspace.session.workspace_download_formats
    && Object.keys(workspace.session.workspace_download_formats).length > 0,
  )
  const supportsDirectSubmit = useMemo(
    () => supportsDirectSubmission(workspace.session, workspace.submission_history),
    [workspace.session, workspace.submission_history],
  )
  const submissionDestinationLabel = resolveProviderShortLabelFromMetadata(
    documentSourceQuery.data?.presentation ?? null,
  )
  const hasActiveFilter = statusFilter !== 'all' || normalizedSearch.length > 0
  const shouldShowReferenceControl = Boolean(
    workspaceDocument.reference_curie
    || (documentSourceQuery.data?.importEnabled === true && workspaceDocument.reference_source !== 'imported')
    || documentSourceQuery.isError,
  )

  return (
    <Box
      sx={{
        flex: 1,
        display: 'flex',
        flexDirection: 'column',
        minHeight: 0,
        overflow: 'hidden',
      }}
    >
      <WorkspaceShell
        headerSlot={(
          <WorkspaceHeader
            backHref={backHref}
            backState={backState}
            isPdfVisible={isPdfVisible}
            livePendingSupplements={livePendingSupplements}
            onShowPdf={showPdf}
            referenceSlot={shouldShowReferenceControl ? (
              <DocumentReferenceControl
                key={workspace.session.session_id}
                actions={documentReferenceActions}
                document={workspaceDocument}
                importEnabled={documentSourceQuery.data?.importEnabled === true}
                onChanged={handleDocumentReferenceChanged}
                onRetrySource={() => void documentSourceQuery.refetch()}
                presentation={documentSourceQuery.data?.presentation ?? null}
                sourceCheckFailed={documentSourceQuery.isError}
                variant="inline"
              />
            ) : null}
            navigationSlot={(
              <>
                {queueNavigationState?.queueRequest ? (
                  <WorkspaceSessionNavigation
                    currentSessionId={workspace.session.session_id}
                    inventoryReturn={queueNavigationState.inventoryReturn}
                    queueContext={queueNavigationState.queueContext}
                    queueRequest={queueNavigationState.queueRequest}
                  />
                ) : null}

                {supportsDirectSubmit ? (
                  <WorkspaceDirectSubmitControls
                    candidates={candidates}
                    disabled={decisionPending}
                    hasUnsavedChanges={autosave.hasPendingEdits}
                    onOpenSubmit={() => {
                      void handleOpenDirectSubmit()
                    }}
                    onRetryPending={(submission) => {
                      void handleHeaderRetrySubmission(submission)
                    }}
                    retrying={retryingSubmission}
                    session={workspace.session}
                    submissionHistory={workspace.submission_history}
                  />
                ) : null}

                <Button
                  aria-controls={exportMenuAnchorEl ? 'workspace-export-menu' : undefined}
                  aria-expanded={exportMenuAnchorEl ? 'true' : undefined}
                  aria-haspopup="menu"
                  endIcon={<KeyboardArrowDownRoundedIcon sx={{ fontSize: 15 }} />}
                  onClick={(event) => setExportMenuAnchorEl(event.currentTarget)}
                  size="small"
                  startIcon={<FileDownloadOutlinedIcon sx={{ fontSize: 15 }} />}
                  sx={tactileButtonSx}
                  variant="outlined"
                >
                  Export
                </Button>

                <Tooltip title="Session actions">
                  <IconButton
                    aria-controls={moreMenuAnchorEl ? 'workspace-more-menu' : undefined}
                    aria-expanded={moreMenuAnchorEl ? 'true' : undefined}
                    aria-haspopup="menu"
                    aria-label="Session actions"
                    onClick={(event) => setMoreMenuAnchorEl(event.currentTarget)}
                    size="small"
                    sx={tactileIconButtonSx}
                  >
                    <MoreHorizRoundedIcon sx={{ fontSize: 17 }} />
                  </IconButton>
                </Tooltip>
              </>
            )}
            session={workspace.session}
          />
        )}
        workPaneSlot={(
          <Box
            data-testid="curation-grid-work-pane"
            sx={{
              display: 'flex',
              flex: 1,
              flexDirection: 'column',
              minHeight: 0,
              minWidth: 0,
              overflow: 'hidden',
              position: 'relative',
            }}
          >
            <WorkspaceNoticeStrip notices={notices} />

            {/* Bar 2: Unified Grid Filter & Action Bar */}
            <WorkPaneToolbar
              decisionPending={decisionPending}
              density={density}
              isPdfVisible={isPdfVisible}
              onAcceptAllValidated={() => {
                void handleAcceptAllValidated()
              }}
              onAddObject={() => setManualObjectDialogOpen(true)}
              onClearPins={() => setPinnedColumnKeys([])}
              onDensityChange={setDensity}
              onSearchQueryChange={setSearchQuery}
              onShowIdentifiersChange={setShowIdentifiers}
              onStatusFilterChange={setStatusFilter}
              onTogglePdf={isPdfVisible ? focusGrid : showPdf}
              pinnedColumnCount={activePinnedColumnKeys.length}
              searchInputRef={searchInputRef}
              searchQuery={searchQuery}
              showIdentifiers={showIdentifiers}
              statusCounts={statusCounts}
              statusFilter={statusFilter}
              validatedPendingCount={validatedPendingCount}
            />

            {filteredGridModel ? (
              <InteractiveHorizontalCurationGrid
                canAcceptCandidate={canAcceptCandidateById}
                decisionPending={decisionPending}
                density={density}
                emptyState={hasActiveFilter ? (
                  <Stack spacing={1.25} sx={{ alignItems: 'center', py: 2 }}>
                    <Typography sx={{ fontSize: '0.8125rem', color: 'text.secondary' }}>
                      No records match the current filter.
                    </Typography>
                    <Button
                      onClick={() => {
                        setStatusFilter('all')
                        setSearchQuery('')
                      }}
                      size="small"
                      variant="outlined"
                      sx={{ fontSize: '0.75rem', fontWeight: 500, textTransform: 'none' }}
                    >
                      Clear filters
                    </Button>
                  </Stack>
                ) : undefined}
                hideFooter
                model={filteredGridModel}
                columnFilters={effectiveColumnFilters}
                onAcceptCandidate={(id) => handleDecision(id, 'accept')}
                onColumnFiltersChange={setColumnFilters}
                onEnsurePdfVisible={() => {
                  if (!isPdfVisible) {
                    showPdf()
                  }
                }}
                onPinnedColumnKeysChange={setPinnedColumnKeys}
                onRejectCandidate={(id, reason) => handleDecision(id, 'reject', reason)}
                onReviewChanged={refreshAfterReview}
                onSortStateChange={setColumnSortState}
                pinnedColumnKeys={activePinnedColumnKeys}
                rejectRequest={rejectRequest}
                showIdentifiers={showIdentifiers}
                sortState={effectiveColumnSortState}
                toggleInspectorSignal={toggleInspectorSignal}
              />
            ) : envelopeRowsQuery.isPending ? (
              <Box sx={{ flex: 1, p: 2 }}>
                <Typography role="status" sx={{ fontSize: '0.8125rem', color: 'text.secondary' }}>
                  Loading review fields…
                </Typography>
              </Box>
            ) : (
              <Box sx={{ flex: 1 }} />
            )}

            {/* Slim Footer Bar (~30px inside curation-grid-work-pane) */}
            <Box
              component="footer"
              data-testid="workspace-slim-footer"
              sx={{
                minHeight: 30,
                px: 1.75,
                py: 0.5,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 1.25,
                borderTop: `1px solid ${theme.palette.divider}`,
                backgroundColor: theme.palette.mode === 'dark'
                  ? alpha(theme.palette.common.white, 0.025)
                  : '#f8fafd',
                fontSize: '0.6875rem',
                color: 'text.secondary',
                flexShrink: 0,
              }}
            >
              <Stack
                direction="row"
                spacing={1.5}
                useFlexGap
                sx={{ alignItems: 'center', flexWrap: 'wrap', minWidth: 0 }}
              >
                <Typography
                  aria-label="Authoritative validation summary"
                  component="span"
                  sx={{ fontSize: '0.6875rem', color: 'text.secondary' }}
                >
                  {validationCounts.validated} validated · {validationCounts.blocking} need attention
                  {validationCounts.stale > 0 ? ` · ${validationCounts.stale} stale` : ''}
                  {validationCounts.openFindings > 0 ? ` · ${validationCounts.openFindings} open findings` : ''}
                </Typography>

                {hiddenCount > 0 ? (
                  <ButtonBase
                    disabled={hiddenRecords.length === 0}
                    onClick={() => setHiddenDialogOpen(true)}
                    sx={{
                      fontSize: '0.6875rem',
                      fontWeight: 500,
                      color: 'primary.main',
                      textDecoration: 'underline',
                      textUnderlineOffset: '2px',
                    }}
                  >
                    {hiddenCount} hidden ↗
                  </ButtonBase>
                ) : null}

                {retiredRecords.length > 0 ? (
                  <ButtonBase
                    onClick={() => setRetiredDialogOpen(true)}
                    sx={{
                      fontSize: '0.6875rem',
                      fontWeight: 500,
                      color: 'primary.main',
                      textDecoration: 'underline',
                      textUnderlineOffset: '2px',
                    }}
                  >
                    {retiredRecords.length} retired ↗
                  </ButtonBase>
                ) : null}
              </Stack>

              <Stack
                direction="row"
                spacing={1}
                sx={{ alignItems: 'center', flexShrink: 0 }}
              >
                <Typography
                  component="span"
                  sx={{
                    fontSize: '0.6875rem',
                    color: 'text.secondary',
                    display: { xs: 'none', md: 'inline' },
                  }}
                >
                  j/k row · a accept · r reject · e inspect · [ PDF
                </Typography>
                <ButtonBase
                  aria-label="Keyboard shortcuts"
                  onClick={() => setShortcutsDialogOpen(true)}
                  sx={{
                    px: 0.625,
                    py: 0.125,
                    borderRadius: '4px',
                    border: `1px solid ${theme.palette.divider}`,
                    backgroundColor: theme.palette.background.paper,
                    fontFamily: MONO_FONT_FAMILY,
                    fontSize: '0.6875rem',
                    color: 'text.secondary',
                    '&:hover': {
                      color: 'text.primary',
                      borderColor: alpha(theme.palette.primary.main, 0.45),
                    },
                  }}
                >
                  ?
                </ButtonBase>
              </Stack>
            </Box>
          </Box>
        )}
      />

      {/* Export Menu */}
      <Menu
        anchorEl={exportMenuAnchorEl}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        id="workspace-export-menu"
        onClose={() => setExportMenuAnchorEl(null)}
        open={Boolean(exportMenuAnchorEl)}
        slotProps={{
          paper: {
            sx: {
              mt: 0.5,
              minWidth: 220,
              borderRadius: '8px',
              border: `1px solid ${theme.palette.divider}`,
            },
          },
        }}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        {hasDownloadFormats ? (
          <Typography
            sx={{
              px: 1.5,
              py: 0.5,
              fontSize: '0.6875rem',
              fontWeight: 600,
              color: 'text.secondary',
            }}
          >
            Download workspace
          </Typography>
        ) : null}
        {workspace.session.workspace_download_formats ? (
          <WorkspaceDownloadButtons
            canDownload={workspaceDownload.canDownload}
            disabled={autosave.hasPendingEdits || decisionPending}
            formats={workspace.session.workspace_download_formats}
            isDownloading={workspaceDownload.isDownloading}
            onDownload={workspaceDownload.download}
            onDownloadStart={() => setExportMenuAnchorEl(null)}
          />
        ) : null}
        {hasDownloadFormats ? <Divider sx={{ my: 0.5 }} /> : null}
        <MenuItem
          onClick={() => {
            setExportMenuAnchorEl(null)
            setBenchmarkSnapshotDialogOpen(true)
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Send snapshot to Benchmark
        </MenuItem>
      </Menu>

      {/* Session Overflow Menu */}
      <Menu
        anchorEl={moreMenuAnchorEl}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        id="workspace-more-menu"
        onClose={() => setMoreMenuAnchorEl(null)}
        open={Boolean(moreMenuAnchorEl)}
        slotProps={{
          paper: {
            sx: {
              mt: 0.5,
              minWidth: 215,
              borderRadius: '8px',
              border: `1px solid ${theme.palette.divider}`,
            },
          },
        }}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        <MenuItem
          onClick={() => {
            setMoreMenuAnchorEl(null)
            setRevalidationDialogOpen(true)
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Revalidate all records
        </MenuItem>
        <MenuItem
          onClick={() => {
            setMoreMenuAnchorEl(null)
            if (SUBMISSION_PREVIEW_ENABLED || supportsDirectSubmit) {
              void handleOpenSubmissionDialog('preview')
              return
            }
            setSubmissionWipDialogOpen(true)
          }}
          sx={{ fontSize: '0.75rem', minHeight: 32 }}
        >
          Preview submission
        </MenuItem>
        <Divider sx={{ my: 0.5 }} />
        <MenuItem
          onClick={() => {
            setMoreMenuAnchorEl(null)
            const sessionIdToCopy = workspace.session.session_id
            const clipboard = typeof navigator === 'undefined' ? undefined : navigator.clipboard
            if (!clipboard || typeof clipboard.writeText !== 'function') {
              setTableError(
                `Could not copy Session ID (${sessionIdToCopy}). Clipboard access is unavailable; open the paper details popover to copy it manually.`
              )
              return
            }
            void clipboard.writeText(sessionIdToCopy).then(
              () => {
                if (mountedRef.current) {
                  setTableError(null)
                }
              },
              () => {
                if (mountedRef.current) {
                  setTableError(
                    `Could not copy Session ID (${sessionIdToCopy}). Open the paper details popover to copy it manually.`
                  )
                }
              }
            )
          }}
          sx={{ display: 'flex', justifyContent: 'space-between', gap: 1.5, fontSize: '0.75rem', minHeight: 32 }}
        >
          <span>Copy Session ID</span>
          <Box
            component="span"
            sx={{
              color: 'text.secondary',
              fontFamily: MONO_FONT_FAMILY,
              fontSize: '0.6875rem',
            }}
          >
            {workspace.session.session_id.slice(0, 10)}
          </Box>
        </MenuItem>
      </Menu>

      {/* Revalidate All Dialog */}
      <Dialog open={revalidationDialogOpen} onClose={() => setRevalidationDialogOpen(false)}>
        <DialogTitle>Revalidate all records</DialogTitle>
        <DialogContent>
          <RevalidationControls
            sessionId={workspace.session.session_id}
            beforeChange={async () => {
              if (!await autosave.flush()) {
                throw new Error('Save your current edits before requesting validation.')
              }
            }}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRevalidationDialogOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>

      {/* Hidden Records Dialog */}
      <Dialog
        fullWidth
        maxWidth="sm"
        onClose={() => setHiddenDialogOpen(false)}
        open={hiddenDialogOpen}
      >
        <DialogTitle>Hidden records ({hiddenRecords.length})</DialogTitle>
        <DialogContent dividers>
          <HiddenRecordsPanel
            defaultExpanded
            isFlowSession={Boolean(workspace.session.flow_run_id)}
            records={hiddenRecords}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setHiddenDialogOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>

      {/* Retired Records Dialog */}
      <Dialog
        fullWidth
        maxWidth="md"
        onClose={() => setRetiredDialogOpen(false)}
        open={retiredDialogOpen}
      >
        <DialogTitle>Retired records ({retiredRecords.length})</DialogTitle>
        <DialogContent dividers>
          {retiredRecords.length > 0 ? (
            <RetiredRecordsPanel
              beforeChange={async () => {
                if (!await autosave.flush()) {
                  throw new Error('Save your edits before restoring a record.')
                }
              }}
              defaultExpanded
              onChanged={refreshAfterReview}
              records={retiredRecords}
            />
          ) : (
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              No retired records remain in this session.
            </Typography>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRetiredDialogOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>

      {/* Keyboard Shortcuts Dialog */}
      <Dialog
        fullWidth
        maxWidth="xs"
        onClose={() => setShortcutsDialogOpen(false)}
        open={shortcutsDialogOpen}
      >
        <DialogTitle>Keyboard shortcuts</DialogTitle>
        <DialogContent dividers>
          <Stack spacing={1}>
            {KEYBOARD_SHORTCUT_ROWS.map((item) => (
              <Stack
                direction="row"
                key={item.keys}
                sx={{ alignItems: 'center', justifyContent: 'space-between', gap: 2 }}
              >
                <Typography sx={{ fontSize: '0.8125rem', color: 'text.primary' }}>
                  {item.description}
                </Typography>
                <Box
                  component="kbd"
                  sx={{
                    px: 0.75,
                    py: 0.25,
                    borderRadius: '4px',
                    border: `1px solid ${theme.palette.divider}`,
                    backgroundColor: theme.palette.background.default,
                    fontFamily: MONO_FONT_FAMILY,
                    fontSize: '0.6875rem',
                    color: 'text.secondary',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {item.keys}
                </Box>
              </Stack>
            ))}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setShortcutsDialogOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>

      {SUBMISSION_PREVIEW_ENABLED || supportsDirectSubmit ? (
        <SubmissionPreviewDialog
          candidates={candidates}
          destinationLabel={submissionDestinationLabel}
          expectedEnvelopeRevisions={expectedEnvelopeRevisions}
          initialMode={submissionDialogInitialMode}
          referenceChangeCount={referenceChangeCount}
          onClose={() => setSubmissionDialogOpen(false)}
          onRetry={handleRetrySubmission}
          onSubmit={handleSubmitPreview}
          open={submissionDialogOpen}
          session={workspace.session}
        />
      ) : null}

      <BenchmarkSnapshotDialog
        envelopes={benchmarkEnvelopeOptions}
        hasUnsavedChanges={hasUnsavedEnvelopeChanges}
        onClose={() => setBenchmarkSnapshotDialogOpen(false)}
        open={benchmarkSnapshotDialogOpen}
        sessionId={workspace.session.session_id}
      />

      {/* Submission preview is intentionally disabled while the export/submit workflow is being rebuilt. */}
      <Dialog
        open={submissionWipDialogOpen}
        onClose={() => setSubmissionWipDialogOpen(false)}
        fullWidth
        maxWidth="sm"
      >
        <DialogTitle>Submission preview is in progress</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            Submission preview and submission actions are a work in progress and are disabled
            at the moment. Curators can continue reviewing and editing objects here; the
            submission workflow will be re-enabled when it is ready.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setSubmissionWipDialogOpen(false)} variant="contained">
            OK
          </Button>
        </DialogActions>
      </Dialog>

      <AddManualObjectDialog
        error={manualObjectError}
        isCreating={manualObjectCreating}
        onCancel={() => {
          setManualObjectError(null)
          setManualObjectDialogOpen(false)
        }}
        onCreate={(draft) => {
          void handleCreateManualObject(draft)
        }}
        open={manualObjectDialogOpen}
      />
    </Box>
  )
}

function CurationWorkspacePage() {
  const location = useLocation()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const { sessionId, candidateId } = useParams<{
    sessionId: string
    candidateId?: string
  }>()
  const workspaceSessionId = typeof sessionId === 'string' && sessionId.length > 0
    ? sessionId
    : null
  const urlFlowRunId = searchParams.get('flow_run_id')?.trim() || null
  const locationQueueState = readCurationQueueNavigationState(location.state)
  const queueNavigationState = useMemo(() => {
    if (locationQueueState) {
      if (urlFlowRunId && !locationQueueState.queueRequest.filters?.flow_run_id) {
        return buildCurationQueueNavigationState(
          {
            ...locationQueueState.queueRequest,
            filters: {
              ...locationQueueState.queueRequest.filters,
              flow_run_id: urlFlowRunId,
            },
          },
          locationQueueState.queueContext,
          locationQueueState.inventoryReturn,
        )
      }
      return locationQueueState
    }
    if (urlFlowRunId) {
      return buildCurationQueueNavigationState({
        filters: { flow_run_id: urlFlowRunId },
        sort_by: 'prepared_at',
        sort_direction: 'desc',
      })
    }
    return null
  }, [locationQueueState, urlFlowRunId])
  const activeQueueFlowRunId =
    queueNavigationState?.queueRequest.filters?.flow_run_id?.trim()
    || urlFlowRunId
    || null
  const inventoryReturn = queueNavigationState?.inventoryReturn ?? null
  const backHref = inventoryReturn?.href
    ?? (activeQueueFlowRunId
      ? `/curation?flow_run_id=${encodeURIComponent(activeQueueFlowRunId)}`
      : '/curation')
  const backState = inventoryReturn
    ? buildCurationInventoryBackState(inventoryReturn)
    : undefined

  const workspaceQuery = useQuery({
    queryKey: ['curation-workspace', workspaceSessionId],
    queryFn: async ({ signal }) => {
      if (!workspaceSessionId) {
        throw new Error('Missing curation session identifier.')
      }

      const loaded = await readWorkspace(workspaceSessionId, { signal })
      signal.throwIfAborted()
      seedWorkspaceReviewRows(queryClient, loaded)
      return loaded
    },
    enabled: workspaceSessionId !== null,
    staleTime: WORKSPACE_STALE_TIME_MS,
    // Autosave keeps uncommitted edits in this cache entry.
    refetchOnWindowFocus: false,
  })

  const workspace = workspaceQuery.data ?? null
  const activeCandidateId = useMemo(
    () => workspace && resolveHydratedCandidateId(workspace, candidateId),
    [workspace, candidateId],
  )

  const setActiveCandidate = useCallback(
    (nextCandidateId: string | null, options?: { replace?: boolean }) => {
      if (!sessionId) {
        return
      }

      const basePath = nextCandidateId
        ? `/curation/${sessionId}/${nextCandidateId}`
        : `/curation/${sessionId}`
      navigate(`${basePath}${location.search}`, {
        replace: options?.replace ?? false,
        state: location.state,
      })
    },
    [location.search, location.state, navigate, sessionId],
  )

  const activeCandidate = useMemo(
    () => findCandidate(workspace?.candidates ?? [], activeCandidateId),
    [activeCandidateId, workspace?.candidates],
  )

  const setWorkspace = useCallback(
    (
      nextWorkspace:
        | CurationWorkspace
        | ((currentWorkspace: CurationWorkspace) => CurationWorkspace),
    ) => {
      if (!workspaceSessionId) {
        return
      }

      queryClient.setQueryData<CurationWorkspace | null>(
        ['curation-workspace', workspaceSessionId],
        (currentWorkspace) => {
          if (!currentWorkspace) {
            return currentWorkspace
          }

          return typeof nextWorkspace === 'function'
            ? nextWorkspace(currentWorkspace)
            : nextWorkspace
        },
      )
    },
    [queryClient, workspaceSessionId],
  )

  const contextValue = useMemo(() => {
    if (!workspace) {
      return null
    }

    return {
      workspace,
      setWorkspace,
      session: workspace.session,
      candidates: workspace.candidates,
      activeCandidateId,
      activeCandidate,
      setActiveCandidate,
    }
  }, [activeCandidate, activeCandidateId, setActiveCandidate, setWorkspace, workspace])

  if (!sessionId) {
    return (
      <Box
        sx={{
          flex: 1,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          p: 3,
        }}
      >
        <Alert
          severity="error"
          action={(
            <Button color="inherit" component={RouterLink} state={backState} to={backHref}>
              Back to inventory
            </Button>
          )}
        >
          Missing curation session identifier.
        </Alert>
      </Box>
    )
  }

  if (workspaceQuery.isLoading) {
    return (
      <Box
        sx={{
          flex: 1,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        <Stack spacing={2} sx={{ alignItems: 'center' }}>
          <CircularProgress />
          <Typography sx={{ color: 'text.secondary' }}>
            Loading curation workspace...
          </Typography>
        </Stack>
      </Box>
    )
  }

  if (!workspace || contextValue === null) {
    const message = workspaceQuery.error instanceof Error
      ? workspaceQuery.error.message
      : 'Unable to load this curation workspace.'

    return (
      <Box
        sx={{
          flex: 1,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          p: 3,
        }}
      >
        <Alert
          severity="error"
          action={(
            <Button color="inherit" onClick={() => void workspaceQuery.refetch()}>
              Try again
            </Button>
          )}
        >
          {message}
        </Alert>
      </Box>
    )
  }

  return (
    <CurationWorkspaceProvider value={contextValue}>
      <CurationWorkspaceRuntimeProvider
        key={workspace.session.session_id}
        routeCandidateId={candidateId ?? null}
      >
        <CurationWorkspacePageContent
          key={workspace.session.session_id}
          backHref={backHref}
          backState={backState}
          queueNavigationState={queueNavigationState}
          loadingWorkspace={workspaceQuery.isFetching}
        />
      </CurationWorkspaceRuntimeProvider>
    </CurationWorkspaceProvider>
  )
}

export default CurationWorkspacePage
