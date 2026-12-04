import HiddenRecordsPanel from '@/features/curation/grid/HiddenRecordsPanel'
import RetiredRecordsPanel from '@/features/curation/grid/RetiredRecordsPanel'
import { useWorkspaceReviewCompletion } from '@/features/curation/workspace/useWorkspaceReviewCompletion'
import RevalidationControls from '@/features/curation/grid/RevalidationControls'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link as RouterLink, useLocation, useNavigate, useParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from '@mui/material'

import {
  buildCurationPDFViewerOwner,
  showPaperFilesInViewer,
} from '@/components/pdfViewer/pdfEvents'
import type { ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { usePersistentPdfWorkspaceLayout } from '@/components/pdfViewer/PersistentPdfWorkspaceLayout'
import { buildManualCandidateDraft } from '@/features/curation/entityTags/workspaceEntityTags'
import {
  buildHorizontalGridModel,
  InteractiveHorizontalCurationGrid,
} from '@/features/curation/grid'
import {
  readCurationQueueNavigationState,
} from '@/features/curation/services/curationQueueNavigationService'
import { SubmissionPreviewDialog } from '@/features/curation/submission'
import {
  bulkAcceptCurationCandidates,
  createManualCurationCandidate,
  executeCurationSubmission,
  fetchCurationWorkspace,
  findDocumentReference,
  linkDocumentReference,
  submitCurationCandidateDecision,
  unlinkDocumentReference,
} from '@/features/curation/services/curationWorkspaceService'
import AddManualObjectDialog, {
  type ManualObjectDraft,
} from '@/features/curation/workspace/AddManualObjectDialog'
import WorkspaceDownloadButtons from '@/features/curation/submission/WorkspaceDownloadButtons'
import BenchmarkSnapshotDialog from '@/features/curation/workspace/BenchmarkSnapshotDialog'
import type {
  CurationCandidate,
  CurationBulkAcceptResponse,
  DomainEnvelopeValidationFindingProjection,
  CurationSubmissionPreviewResponse,
  CurationWorkspace,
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
import WorkspaceHeader from '@/features/curation/workspace/WorkspaceHeader'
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
} from '@/features/curation/workspace/envelopeReviewRowsQuery'
import {
  buildWorkspaceEnvelopeObjectReviewRows,
  envelopeValidationSummariesForProjection,
} from '@/features/curation/workspace/envelopeObjectReviewRows'
import {
  type PdfToFormEvidence,
  usePdfToFormLinking,
} from '@/features/curation/workspace/usePdfToFormLinking'
import WorkPaneToolbar from '@/features/curation/workspace/WorkPaneToolbar'
import {
  countValidatedPending,
  canAcceptPendingCandidate,
  isValidatedPendingCandidate,
} from '@/features/curation/workspace/workPaneToolbar'
import {
  buildWorkspaceExpectedEnvelopeRevisions,
  mergeDecisionsIntoWorkspace,
  mergeSubmissionExecutionIntoWorkspace,
  updateWorkspaceActiveCandidate,
} from '@/features/curation/workspace/workspaceState'

import {
  readWorkspace,
  recordConfirmedWorkspaceUpdate,
  withConfirmedWorkspaceUpdates,
} from '@/features/curation/workspace/workspaceReads'

const WORKSPACE_STALE_TIME_MS = 60_000
// Temporary curator-facing WIP gate. Set true to restore the existing SubmissionPreviewDialog path.
const SUBMISSION_PREVIEW_ENABLED = false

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

function CurationWorkspacePageContent({
  queueNavigationState,
  loadingWorkspace,
}: {
  loadingWorkspace: boolean
  queueNavigationState: ReturnType<typeof readCurationQueueNavigationState>
}) {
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
  usePdfToFormLinking({
    activeCandidateId,
    candidates,
    documentId: workspaceDocumentId,
    evidenceByAnchorId,
    ownerToken: viewerOwnerToken,
    setActiveCandidate,
  })
  const [revalidationDialogOpen, setRevalidationDialogOpen] = useState(false)
  const [manualObjectDialogOpen, setManualObjectDialogOpen] = useState(false)
  const [manualObjectCreating, setManualObjectCreating] = useState(false)
  const [submissionDialogOpen, setSubmissionDialogOpen] = useState(false)
  const [submissionWipDialogOpen, setSubmissionWipDialogOpen] = useState(false)
  const [benchmarkSnapshotDialogOpen, setBenchmarkSnapshotDialogOpen] = useState(false)
  const [tableError, setTableError] = useState<string | null>(null)
  const [decisionPending, setDecisionPending] = useState(false)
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
  const pendingCandidateCount = useMemo(
    () => candidates.filter((candidate) => candidate.status === 'pending').length,
    [candidates],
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
  const selectedCandidate = useMemo(
    () => findCandidate(candidates, activeCandidateId),
    [activeCandidateId, candidates],
  )
  const envelopeReviewRowsError = queryErrorMessage(envelopeRowsQuery.error)

  const handleSubmitPreview = useCallback(async (
    previewResponse: CurationSubmissionPreviewResponse,
  ) => {
    const submissionPayload = previewResponse.submission.payload
    if (!submissionPayload) {
      throw new Error(
        'Direct submission requires a preview payload. Refresh the submission preview and try again.',
      )
    }

    const response = await executeCurationSubmission({
      session_id: workspace.session.session_id,
      idempotency_key: previewResponse.submission.submission_id,
      target_key: previewResponse.submission.target_key,
      candidate_ids: submissionPayload.candidate_ids,
      mode: 'direct_submit',
      expected_envelope_revisions: expectedEnvelopeRevisions,
    })

    setWorkspace((currentWorkspace) =>
      mergeSubmissionExecutionIntoWorkspace(currentWorkspace, response)
    )
  }, [expectedEnvelopeRevisions, setWorkspace, workspace.session.session_id])

  useEffect(() => {
    if (!hydration.isHydrated || !workspaceDocumentId) {
      return
    }
    // One tab per file with a URL; a text paper shows its text tab, so the shared
    // viewer never keeps the paper chat had open before. A paper with no file to
    // show yet clears the viewer.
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

  const refreshWorkspace = useCallback(async (preferredActiveCandidateId: string | null) => {
    const nextWorkspace = await readWorkspace(workspace.session.session_id)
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
  }, [queryClient, setActiveCandidate, setWorkspace, workspace.session.session_id])

  const refreshAfterReview = useCallback(async () => {
    if (!await autosave.flush()) throw new Error('Save your current edits before refreshing the completed validation.')
    await refreshWorkspace(activeCandidateId)
  }, [autosave, activeCandidateId, refreshWorkspace])

  const documentReferenceActions = useMemo<DocumentReferenceActions>(() => ({
    find: (identifier) => findDocumentReference(workspace.session.session_id, identifier),
    link: (identifier) => linkDocumentReference(workspace.session.session_id, identifier),
    unlink: () => unlinkDocumentReference(workspace.session.session_id),
  }), [workspace.session.session_id])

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
      // Fetch fresh session metadata and merge only document reference fields plus monotonic
      // session_version so pending or in-flight candidate edits and drafts are never overwritten.
      void fetchCurationWorkspace(currentSessionId)
        .then((refreshed) => {
          if (!active) {
            return
          }
          setReferenceSyncWarning(null)
          const refreshedDoc = refreshed.session.document
          setWorkspace((current) => ({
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
              },
            },
          }))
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
    queryClient,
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

  const applyConfirmedDecision = (response: CurationBulkAcceptResponse) => {
    const apply = (current: CurationWorkspace) => mergeDecisionsIntoWorkspace(current, response)
    recordConfirmedWorkspaceUpdate(response.session.session_id, apply)
    setWorkspace(apply)
  }

  const handleDecision = async (candidateId: string, action: 'accept' | 'reject') => {
    setTableError(null)
    setDecisionPending(true)
    try {
      if (!await autosave.flush()) {
        throw new Error('Unable to save the current draft before updating this entity.')
      }
      const response = await submitCurationCandidateDecision({
        session_id: workspace.session.session_id,
        candidate_id: candidateId,
        action,
        advance_queue: false,
      })
      applyConfirmedDecision({
        candidates: [response.candidate],
        entity_tags: response.entity_tag ? [response.entity_tag] : [],
        session: response.session,
        action_log: [response.action_log_entry],
      })
    } catch (error) {
      setTableError(error instanceof Error ? error.message : `Unable to ${action} this entity.`)
    } finally {
      setDecisionPending(false)
    }
  }

  const handleAcceptAllValidated = async () => {
    const selectedIds = new Set(candidates.filter(isValidatedPendingCandidate).map((item) => item.candidate_id))
    if (!selectedIds.size) return
    setTableError(null)
    setDecisionPending(true)
    try {
      // Advance the clicked records' conflict tokens only for our own confirmed writes.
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
      setDecisionPending(false)
    }
  }

  const handleCreateManualTag = useCallback(async (tag: ManualObjectDraft) => {
    setTableError(null)

    const templateCandidate = selectEntityTemplateCandidate(candidates, activeCandidateId)
    if (!templateCandidate) {
      const missingTemplateError = new Error(
        'Unable to add an entity because this workspace has no candidate template to clone.',
      )
      setTableError(missingTemplateError.message)
      throw missingTemplateError
    }

    try {
      const timestamp = new Date().toISOString()
      const draft = buildManualCandidateDraft(
        templateCandidate,
        {
          entity_name: tag.entity_name,
          entity_type: tag.entity_type,
          species: tag.species,
          topic: tag.topic,
        },
        timestamp,
      )

      const response = await createManualCurationCandidate({
        session_id: workspace.session.session_id,
        agent_revision_id: templateCandidate.execution_receipt?.agent_revision_id,
        adapter_key: templateCandidate.adapter_key,
        source: 'manual',
        display_label: tag.entity_name.trim(),
        draft,
        evidence_anchors: [],
      })
      await refreshWorkspace(response.candidate.candidate_id)
      setActiveCandidate(response.candidate.candidate_id)
      return response.candidate.candidate_id
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Unable to create this manual entity.'
      setTableError(message)
      throw error
    }
  }, [activeCandidateId, candidates, refreshWorkspace, setActiveCandidate, workspace.session.session_id])

  const handleCreateManualObject = useCallback(async (draft: ManualObjectDraft) => {
    setManualObjectCreating(true)

    try {
      await handleCreateManualTag(draft)
      setManualObjectDialogOpen(false)
    } finally {
      setManualObjectCreating(false)
    }
  }, [handleCreateManualTag])

  return (
    <Box
      sx={{
        flex: 1,
        display: 'flex',
        flexDirection: 'column',
        minHeight: 0,
        overflow: 'hidden',
        gap: 2,
      }}
    >
      {runtimeWarning ? (
        <Alert severity="warning">
          {runtimeWarning}
        </Alert>
      ) : null}

      {referenceSyncWarning ? (
        <Alert severity="warning">
          {referenceSyncWarning}
        </Alert>
      ) : null}

      <RetiredRecordsPanel records={workspace.retired_records ?? []} onChanged={refreshAfterReview}
        beforeChange={async () => { if (!await autosave.flush()) throw new Error('Save your edits before restoring a record.') }} />
      {backgroundReviewError && <Alert severity="error">{backgroundReviewError}</Alert>}
      {tableError ? (
        <Alert severity="error">
          {tableError}
        </Alert>
      ) : null}

      {envelopeReviewRowsError ? (
        <Alert severity="error">
          {envelopeReviewRowsError}
        </Alert>
      ) : null}

      <Dialog open={revalidationDialogOpen} onClose={() => setRevalidationDialogOpen(false)}>
        <DialogTitle>Revalidate all records</DialogTitle>
        <DialogContent><RevalidationControls sessionId={workspace.session.session_id}
          beforeChange={async () => { if (!await autosave.flush()) throw new Error('Save your current edits before requesting validation.') }}
          onChanged={refreshAfterReview} /></DialogContent>
        <DialogActions><Button onClick={() => setRevalidationDialogOpen(false)}>Close</Button></DialogActions>
      </Dialog>
      <WorkspaceShell
        headerSlot={(
          <WorkspaceHeader
            referenceSlot={(
              <DocumentReferenceControl
                key={workspace.session.session_id}
                actions={documentReferenceActions}
                document={workspaceDocument}
                importEnabled={documentSourceQuery.data?.importEnabled === true}
                onChanged={handleDocumentReferenceChanged}
                onRetrySource={() => void documentSourceQuery.refetch()}
                presentation={documentSourceQuery.data?.presentation ?? null}
                sourceCheckFailed={documentSourceQuery.isError}
              />
            )}
            navigationSlot={(
              <Stack spacing={1} sx={{
                width: "100%"
              }}>
                <WorkPaneToolbar
                  decisionPending={decisionPending}
                  isPdfVisible={isPdfVisible}
                  selectedDecision={selectedCandidate ? {
                    label: selectedCandidate.display_label ?? selectedCandidate.candidate_id,
                    status: selectedCandidate.status,
                    canAccept: canAcceptPendingCandidate(selectedCandidate),
                    onAccept: () => void handleDecision(selectedCandidate.candidate_id, 'accept'),
                    onReject: () => void handleDecision(selectedCandidate.candidate_id, 'reject'),
                  } : null}
                  totalCount={candidates.length}
                  pendingCount={pendingCandidateCount}
                  validationCounts={validationCounts}
                  validatedPendingCount={validatedPendingCount}
                  onAcceptAllValidated={() => {
                    void handleAcceptAllValidated()
                  }}
                  onAddObject={() => setManualObjectDialogOpen(true)}
                  onTogglePdf={isPdfVisible ? focusGrid : showPdf}
                />
                <Stack
                  direction="row"
                  spacing={1}
                  useFlexGap
                  sx={{
                    alignItems: "center",
                    flexWrap: "wrap",
                    justifyContent: "flex-end"
                  }}>
                  <Button onClick={() => setRevalidationDialogOpen(true)}>Revalidate all records</Button>
                  <WorkspaceSessionNavigation
                    currentSessionId={workspace.session.session_id}
                    queueContext={queueNavigationState?.queueContext}
                    queueRequest={queueNavigationState?.queueRequest}
                  />
                  {workspace.session.workspace_download_formats && (
                    <WorkspaceDownloadButtons
                      key={workspace.session.session_id}
                      sessionId={workspace.session.session_id}
                      formats={workspace.session.workspace_download_formats}
                      candidates={candidates}
                      disabled={autosave.hasPendingEdits || decisionPending}
                    />
                  )}
                  <Button
                    onClick={() => setBenchmarkSnapshotDialogOpen(true)}
                    size="small"
                    variant="outlined"
                    sx={{
                      borderRadius: 1,
                      fontSize: '0.75rem',
                      fontWeight: 500,
                      letterSpacing: 0,
                      minHeight: 32,
                      py: 0.5,
                      textTransform: 'none',
                    }}
                  >
                    Send snapshot to Benchmark
                  </Button>
                  <Button
                    onClick={() => {
                      if (SUBMISSION_PREVIEW_ENABLED) {
                        setSubmissionDialogOpen(true)
                        return
                      }
                      setSubmissionWipDialogOpen(true)
                    }}
                    size="small"
                    variant="contained"
                    sx={{
                      borderRadius: 1,
                      fontSize: '0.75rem',
                      fontWeight: 500,
                      letterSpacing: 0,
                      minHeight: 32,
                      py: 0.5,
                      textTransform: 'none',
                    }}
                  >
                    Preview submission
                  </Button>
                </Stack>
              </Stack>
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
            }}
          >
            {activeEnvelopeValidationSummaries
              .filter((summary) => summary.findings.some(envelopeFindingRequiresAttention))
              .map((summary) => (
                <Alert
                  key={summary.summary_id}
                  severity={summary.highest_severity === 'blocker' ? 'error' : 'warning'}
                  sx={{ borderRadius: 0 }}
                >
                  <strong>Envelope-level validation:</strong>{' '}
                  {summary.messages.join(' ')} All objects from this envelope are affected.
                  <Typography
                    variant="caption"
                    sx={{
                      display: "block",
                      mt: 0.75
                    }}>
                    Validation details are read-only in this preview.
                  </Typography>
                </Alert>
              ))}
            {horizontalGridModel ? (
              <InteractiveHorizontalCurationGrid model={horizontalGridModel} onReviewChanged={refreshAfterReview} />
            ) : envelopeRowsQuery.isPending ? (
              <Typography role="status">Loading review fields…</Typography>
            ) : !envelopeReviewRowsError ? (
              <Alert severity="error">
                Review fields are unavailable for one or more objects.
              </Alert>
            ) : null}
            <HiddenRecordsPanel records={workspace.hidden_records ?? []} />
          </Box>
        )}
      />

      {SUBMISSION_PREVIEW_ENABLED ? (
        <SubmissionPreviewDialog
          candidates={candidates}
          expectedEnvelopeRevisions={expectedEnvelopeRevisions}
          onClose={() => setSubmissionDialogOpen(false)}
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
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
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
        isCreating={manualObjectCreating}
        onCancel={() => setManualObjectDialogOpen(false)}
        onCreate={(draft) => {
          void handleCreateManualObject(draft)
        }}
        open={manualObjectDialogOpen}
      />
    </Box>
  );
}

function CurationWorkspacePage() {
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { sessionId, candidateId } = useParams<{
    sessionId: string
    candidateId?: string
  }>()
  const workspaceSessionId = typeof sessionId === 'string' && sessionId.length > 0
    ? sessionId
    : null
  const queueNavigationState = readCurationQueueNavigationState(location.state)

  const workspaceQuery = useQuery({
    queryKey: ['curation-workspace', workspaceSessionId],
    queryFn: async () => {
      if (!workspaceSessionId) {
        throw new Error('Missing curation session identifier.')
      }

      const loaded = await readWorkspace(workspaceSessionId)
      const { queryKey, initialData } = curationWorkspaceEnvelopeReviewRowsQueryOptions(loaded)
      if (initialData) queryClient.setQueryData(queryKey, initialData)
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

      navigate(
        nextCandidateId
          ? `/curation/${sessionId}/${nextCandidateId}`
          : `/curation/${sessionId}`,
        {
          replace: options?.replace ?? false,
          state: location.state,
        },
      )
    },
    [location.state, navigate, sessionId],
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
            <Button color="inherit" component={RouterLink} to="/curation">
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
        <Stack spacing={2} sx={{
          alignItems: "center"
        }}>
          <CircularProgress />
          <Typography sx={{
            color: "text.secondary"
          }}>
            Loading curation workspace...
          </Typography>
        </Stack>
      </Box>
    );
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
      <CurationWorkspaceRuntimeProvider routeCandidateId={candidateId ?? null}>
        <CurationWorkspacePageContent queueNavigationState={queueNavigationState} loadingWorkspace={workspaceQuery.isFetching} />
      </CurationWorkspaceRuntimeProvider>
    </CurationWorkspaceProvider>
  )
}

export default CurationWorkspacePage
