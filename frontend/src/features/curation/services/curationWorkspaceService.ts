import type {
  CurationBenchmarkDestinationListResponse,
  CurationBenchmarkHandoffRequest,
  CurationBenchmarkHandoffResponse,
  CurationBenchmarkSnapshotCreateRequest,
  CurationBenchmarkSnapshotCreateResponse,
  CurationBulkAcceptResponse,
  CurationCandidateDecisionRequest,
  CurationCandidateDecisionResponse,
  CurationDocumentReferenceResult,
  CurationManualCandidateCreateRequest,
  CurationManualCandidateCreateResponse,
  CurationCandidateDraftUpdateRequest,
  CurationCandidateDraftUpdateResponse,
  CurationCVOptionsResponse,
  CurationTypeaheadRequest,
  CurationTypeaheadResponse,
  DomainEnvelopeReviewRowsResponse,
  FlowRunSetAsideRecordsResponse,
  CurationEnvelopeFieldPatchRequest,
  CurationEnvelopeFieldPatchResponse,
  CurationValidationFindingWaiveRequest,
  CurationValidationFindingWaiveResponse,
  CurationSubmissionExecuteRequest,
  CurationSubmissionExecuteResponse,
  CurationSubmissionRetryRequest,
  CurationSubmissionRetryResponse,
  CurationSessionUpdateRequest,
  CurationSessionUpdateResponse,
  CurationSubmissionPreviewRequest,
  CurationSubmissionPreviewResponse,
  CurationWorkspace,
  CurationWorkspaceResponse,
} from '@/features/curation/types'
import { readCurationApiErrorDetails } from './api'

interface CurationWorkspaceRequestOptions {
  keepalive?: boolean
  signal?: AbortSignal
}

export class CurationWorkspaceRequestError extends Error {
  readonly status: number
  /** The refusal's machine code (`detail.error`), or null when it has none. */
  readonly code: string | null
  /** Structured validation blocker messages returned in `detail.validation_errors`, if any. */
  readonly validationErrors: string[]

  constructor(
    status: number,
    message: string,
    code: string | null,
    validationErrors: string[] = [],
  ) {
    super(message)
    this.name = 'CurationWorkspaceRequestError'
    this.status = status
    this.code = code
    this.validationErrors = validationErrors
  }
}

export interface DomainEnvelopeReviewRowsRequest {
  envelope_id: string
  envelope_revision?: number | null
}

async function fetchCurationWorkspaceJson<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const headers = new Headers(init?.headers)
  if (init?.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const response = await fetch(path, {
    credentials: 'include',
    ...init,
    headers,
  })

  if (!response.ok) {
    const details = await readCurationApiErrorDetails(response)
    throw new CurationWorkspaceRequestError(
      response.status,
      details.message,
      details.code,
      details.validationErrors,
    )
  }

  return response.json() as Promise<T>
}

export function buildDomainEnvelopeReviewRowsPath(
  request: DomainEnvelopeReviewRowsRequest,
): string {
  const query = new URLSearchParams()
  if (typeof request.envelope_revision === 'number') {
    query.set('revision', String(request.envelope_revision))
  }

  const encodedEnvelopeId = encodeURIComponent(request.envelope_id)
  const queryString = query.toString()
  return `/api/curation-workspace/domain-envelopes/${encodedEnvelopeId}/review-rows${
    queryString ? `?${queryString}` : ''
  }`
}

export function buildCurationWorkspaceEnvelopeReviewRowsRequests(
  workspace: CurationWorkspace,
): DomainEnvelopeReviewRowsRequest[] {
  const requestsByKey = new Map<string, DomainEnvelopeReviewRowsRequest>()

  for (const candidate of workspace.candidates) {
    const projectionRef = candidate.projection_ref
    if (!projectionRef) {
      continue
    }

    const key = `${projectionRef.envelope_id}:${projectionRef.envelope_revision}`
    if (!requestsByKey.has(key)) {
      requestsByKey.set(key, {
        envelope_id: projectionRef.envelope_id,
        envelope_revision: projectionRef.envelope_revision,
      })
    }
  }

  return Array.from(requestsByKey.values())
}

export async function fetchDomainEnvelopeReviewRows(
  request: DomainEnvelopeReviewRowsRequest,
): Promise<DomainEnvelopeReviewRowsResponse> {
  return fetchCurationWorkspaceJson<DomainEnvelopeReviewRowsResponse>(
    buildDomainEnvelopeReviewRowsPath(request),
  )
}

export async function fetchCurationWorkspaceEnvelopeReviewRows(
  workspace: CurationWorkspace,
): Promise<DomainEnvelopeReviewRowsResponse[]> {
  const requests = buildCurationWorkspaceEnvelopeReviewRowsRequests(workspace)
  return Promise.all(requests.map((request) => fetchDomainEnvelopeReviewRows(request)))
}

export function buildFlowRunSetAsideRecordsPath(flowRunId: string, documentId: string): string {
  const query = new URLSearchParams({ document_id: documentId })
  return `/api/curation-workspace/flow-runs/${encodeURIComponent(flowRunId)}/set-aside-records?${query.toString()}`
}

/** Read-only list of the records a flow run's review set aside for one document. */
export async function fetchFlowRunSetAsideRecords(
  flowRunId: string,
  documentId: string,
  options: CurationWorkspaceRequestOptions & { includedKeys?: string[] } = {},
): Promise<FlowRunSetAsideRecordsResponse> {
  return fetchCurationWorkspaceJson<FlowRunSetAsideRecordsResponse>(
    buildFlowRunSetAsideRecordsPath(flowRunId, documentId),
    {
      signal: options.signal,
      ...(options.includedKeys !== undefined && {
        method: 'POST',
        body: JSON.stringify({ included_keys: options.includedKeys }),
      }),
    },
  )
}

export async function fetchCurationWorkspace(
  sessionId: string,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationWorkspace> {
  const payload = await fetchCurationWorkspaceJson<CurationWorkspaceResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(sessionId)}?include_workspace=true`,
    { signal: options.signal },
  )

  return payload.workspace
}

export async function fetchBenchmarkDestinations(): Promise<CurationBenchmarkDestinationListResponse> {
  return fetchCurationWorkspaceJson<CurationBenchmarkDestinationListResponse>(
    '/api/curation-workspace/benchmark-destinations',
  )
}

export async function createCurationBenchmarkSnapshot(
  sessionId: string,
  envelopeId: string,
  request: CurationBenchmarkSnapshotCreateRequest,
): Promise<CurationBenchmarkSnapshotCreateResponse> {
  return fetchCurationWorkspaceJson<CurationBenchmarkSnapshotCreateResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(sessionId)}/envelopes/${encodeURIComponent(envelopeId)}/benchmark-snapshots`,
    { method: 'POST', body: JSON.stringify(request) },
  )
}

export async function handoffCurationBenchmarkSnapshot(
  snapshotId: string,
  request: CurationBenchmarkHandoffRequest,
): Promise<CurationBenchmarkHandoffResponse> {
  return fetchCurationWorkspaceJson<CurationBenchmarkHandoffResponse>(
    `/api/curation-workspace/benchmark-snapshots/${encodeURIComponent(snapshotId)}/handoffs`,
    { method: 'POST', body: JSON.stringify(request) },
  )
}

export async function retryCurationBenchmarkHandoff(
  snapshotId: string,
  request: CurationBenchmarkHandoffRequest,
): Promise<CurationBenchmarkHandoffResponse> {
  return fetchCurationWorkspaceJson<CurationBenchmarkHandoffResponse>(
    `/api/curation-workspace/benchmark-snapshots/${encodeURIComponent(snapshotId)}/handoffs/retry`,
    { method: 'POST', body: JSON.stringify(request) },
  )
}

export async function updateCurationSession(
  request: CurationSessionUpdateRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationSessionUpdateResponse> {
  return fetchCurationWorkspaceJson<CurationSessionUpdateResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}`,
    {
      method: 'PATCH',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
      signal: options.signal,
    },
  )
}

export async function createManualCurationCandidate(
  request: CurationManualCandidateCreateRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationManualCandidateCreateResponse> {
  return fetchCurationWorkspaceJson<CurationManualCandidateCreateResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/candidates`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

export async function autosaveCurationCandidateDraft(
  request: CurationCandidateDraftUpdateRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationCandidateDraftUpdateResponse> {
  return fetchCurationWorkspaceJson<CurationCandidateDraftUpdateResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/candidates/${
      encodeURIComponent(request.candidate_id)
    }/draft`,
    {
      method: 'PATCH',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

export interface CurationCVOptionsRequest {
  sessionId: string
  envelopeId: string
  objectId: string
  fieldPath: string
}

export async function fetchCurationCVOptions(
  request: CurationCVOptionsRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationCVOptionsResponse> {
  const params = new URLSearchParams({
    object_id: request.objectId,
    field_path: request.fieldPath,
  })
  return fetchCurationWorkspaceJson<CurationCVOptionsResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.sessionId)}/envelopes/${
      encodeURIComponent(request.envelopeId)
    }/cv-options?${params.toString()}`,
    {
      method: 'GET',
      signal: options.signal,
    },
  )
}

export interface CurationTypeaheadSearchRequest {
  sessionId: string
  envelopeId: string
  objectId: string
  fieldPath: string
  query: string
  scopeChoice?: string | null
  routeChoice?: string | null
  includeCurrentStatus?: boolean
}

export async function searchCurationTypeahead(
  request: CurationTypeaheadSearchRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationTypeaheadResponse> {
  const payload: CurationTypeaheadRequest = {
    object_id: request.objectId,
    field_path: request.fieldPath,
    query: request.query,
    scope_choice: request.scopeChoice ?? null,
    route_choice: request.routeChoice ?? null,
    include_current_status: Boolean(request.includeCurrentStatus),
  }
  return fetchCurationWorkspaceJson<CurationTypeaheadResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.sessionId)}/envelopes/${
      encodeURIComponent(request.envelopeId)
    }/typeahead`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
      signal: options.signal,
    },
  )
}

export async function patchCurationEnvelopeField(
  request: CurationEnvelopeFieldPatchRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationEnvelopeFieldPatchResponse> {
  return fetchCurationWorkspaceJson<CurationEnvelopeFieldPatchResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/envelopes/${
      encodeURIComponent(request.envelope_id)
    }/field`,
    {
      method: 'PATCH',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

export async function waiveCurationValidationFinding(
  request: CurationValidationFindingWaiveRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationValidationFindingWaiveResponse> {
  return fetchCurationWorkspaceJson<CurationValidationFindingWaiveResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/envelopes/${
      encodeURIComponent(request.envelope_id)
    }/validation-findings/${encodeURIComponent(request.finding_id)}/waive`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

export function bulkAcceptCurationCandidates(
  sessionId: string,
  expectedUpdatedAt: Record<string, string>,
): Promise<CurationBulkAcceptResponse> {
  return fetchCurationWorkspaceJson<CurationBulkAcceptResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(sessionId)}/bulk-accept`,
    { method: 'POST', body: JSON.stringify({ expected_updated_at: expectedUpdatedAt }) },
  )
}

export async function submitCurationCandidateDecision(
  request: CurationCandidateDecisionRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationCandidateDecisionResponse> {
  return fetchCurationWorkspaceJson<CurationCandidateDecisionResponse>(
    `/api/curation-workspace/candidates/${encodeURIComponent(request.candidate_id)}/decision`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

function documentReferencePath(sessionId: string): string {
  return `/api/curation-workspace/sessions/${encodeURIComponent(sessionId)}/document-reference`
}

export async function findDocumentReference(
  sessionId: string,
  identifier: string,
): Promise<CurationDocumentReferenceResult> {
  return fetchCurationWorkspaceJson<CurationDocumentReferenceResult>(
    `${documentReferencePath(sessionId)}/find`,
    { method: 'POST', body: JSON.stringify({ identifier }) },
  )
}

export async function linkDocumentReference(
  sessionId: string,
  identifier: string,
): Promise<CurationDocumentReferenceResult> {
  return fetchCurationWorkspaceJson<CurationDocumentReferenceResult>(
    documentReferencePath(sessionId),
    { method: 'PUT', body: JSON.stringify({ identifier }) },
  )
}

export async function unlinkDocumentReference(
  sessionId: string,
): Promise<CurationDocumentReferenceResult> {
  return fetchCurationWorkspaceJson<CurationDocumentReferenceResult>(
    documentReferencePath(sessionId),
    { method: 'DELETE' },
  )
}

export async function fetchSubmissionPreview(
  request: CurationSubmissionPreviewRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationSubmissionPreviewResponse> {
  const preview = await fetchCurationWorkspaceJson<CurationSubmissionPreviewResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/submission-preview`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
  if (
    request.mode === 'direct_submit'
    && preview.confirmation_summary
    && preview.submission.status === 'preview_ready'
    && preview.submission.payload?.candidate_ids.length
    && !preview.preview_proof
  ) {
    throw new Error('This confirmation is incomplete. Re-check the preview before sending.')
  }
  return preview
}

export async function executeCurationSubmission(
  request: CurationSubmissionExecuteRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationSubmissionExecuteResponse> {
  return fetchCurationWorkspaceJson<CurationSubmissionExecuteResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(request.session_id)}/submit`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
    },
  )
}

export async function retryCurationSubmission(
  sessionId: string,
  request: CurationSubmissionRetryRequest,
  options: CurationWorkspaceRequestOptions = {},
): Promise<CurationSubmissionRetryResponse> {
  return fetchCurationWorkspaceJson<CurationSubmissionRetryResponse>(
    `/api/curation-workspace/sessions/${encodeURIComponent(sessionId)}/submissions/${
      encodeURIComponent(request.submission_id)
    }/retry`,
    {
      method: 'POST',
      body: JSON.stringify(request),
      keepalive: options.keepalive,
      signal: options.signal,
    },
  )
}
