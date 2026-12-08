import { LIBRARY_REMOVE_TEXT } from '@/components/weaviate/paperFileReasonText'
import { fetchCurationSessionList } from '@/features/curation/inventory/curationInventoryService'
import {
  RESULT_QUOTES_REMOVED_FILE_ERROR_CODE,
  readCurationApiError,
  readCurationApiErrorWithCode,
} from '@/features/curation/services/api'
import {
  buildCurationQueueNavigationState,
} from '@/features/curation/services/curationQueueNavigationService'
import { CurationWorkspaceRequestError } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationDocumentBootstrapAvailabilityResponse,
  CurationDocumentBootstrapResponse,
} from '@/features/curation/types'

export interface CurationWorkspaceLaunchTarget {
  sessionId?: string | null
  documentId?: string | null
  flowRunId?: string | null
  queueFlowRunId?: string | null
  originSessionId?: string | null
  adapterKeys?: string[]
}

export interface OpenCurationWorkspaceOptions extends CurationWorkspaceLaunchTarget {
  navigate: (path: string, options?: { state?: unknown }) => void
}

export interface CurationWorkspaceLaunchAvailability {
  existingSessionId: string | null
  canBootstrap: boolean
}

export function normalizeCurationWorkspaceScopeValues(values?: string[] | null): string[] {
  return [...new Set((values ?? []).map((value) => value.trim()).filter(Boolean))]
}

function resolveSingleScopeValue(values?: string[] | null): string | null {
  const normalizedValues = normalizeCurationWorkspaceScopeValues(values)
  return normalizedValues.length === 1 ? normalizedValues[0] : null
}

function assertWorkspaceTarget(target: CurationWorkspaceLaunchTarget) {
  if (target.sessionId || target.documentId) {
    return
  }

  throw new Error('Opening the curation workspace requires a session or document target.')
}

function buildBootstrapRequest(target: CurationWorkspaceLaunchTarget) {
  const adapterKey = resolveSingleScopeValue(target.adapterKeys)

  return {
    ...(adapterKey ? { adapter_key: adapterKey } : {}),
    ...(target.flowRunId ? { flow_run_id: target.flowRunId } : {}),
    ...(target.originSessionId ? { origin_session_id: target.originSessionId } : {}),
  }
}

async function canBootstrapCurationSession(
  target: CurationWorkspaceLaunchTarget
): Promise<boolean> {
  assertWorkspaceTarget(target)

  if (!target.documentId) {
    return false
  }

  const params = new URLSearchParams()
  const request = buildBootstrapRequest(target)
  Object.entries(request).forEach(([key, value]) => {
    if (value) {
      params.set(key, value)
    }
  })

  const query = params.toString()
  const response = await fetch(
    `/api/curation-workspace/documents/${encodeURIComponent(target.documentId)}/bootstrap-availability${query ? `?${query}` : ''}`,
    {
      credentials: 'include',
    }
  )

  if (!response.ok) {
    throw new Error(await readCurationApiError(response))
  }

  const payload = await response.json() as CurationDocumentBootstrapAvailabilityResponse
  return payload.eligible
}

export async function findExistingCurationSessionId(
  target: CurationWorkspaceLaunchTarget
): Promise<string | null> {
  if (target.sessionId) {
    return target.sessionId
  }

  assertWorkspaceTarget(target)
  const singleAdapterKey = resolveSingleScopeValue(target.adapterKeys)

  let response: Awaited<ReturnType<typeof fetchCurationSessionList>>
  try {
    response = await fetchCurationSessionList({
      filters: {
        document_id: target.documentId ?? null,
        flow_run_id: target.flowRunId ?? null,
        origin_session_id: target.originSessionId ?? null,
        adapter_keys: normalizeCurationWorkspaceScopeValues(target.adapterKeys),
      },
      sort_by: 'prepared_at',
      sort_direction: 'desc',
      page: 1,
      page_size: singleAdapterKey ? 1 : 2,
    })
  } catch (error) {
    if (error instanceof CurationWorkspaceRequestError) {
      throw new CurationWorkspaceRequestError(
        error.status,
        'Could not open the curation workspace.',
        error.code,
      )
    }
    throw new CurationWorkspaceRequestError(
      0,
      'Could not open the curation workspace.',
      null,
    )
  }

  const distinctAdapterKeys = [
    ...new Set(
      response.sessions
        .map((session) => session.adapter?.adapter_key)
        .filter((value): value is string => Boolean(value)),
    ),
  ]

  if (
    !singleAdapterKey
    && (
      distinctAdapterKeys.length > 1
      || (distinctAdapterKeys.length === 0 && response.sessions.length > 1)
    )
  ) {
    throw new Error(
      'Multiple prepared curation sessions are available for this document. Choose an adapter-specific entry point or open Curation Inventory to select one.',
    )
  }

  return response.sessions[0]?.session_id ?? null
}

/** @deprecated No longer used by UI components — availability is now resolved at click time. */
export async function getCurationWorkspaceLaunchAvailability(
  target: CurationWorkspaceLaunchTarget
): Promise<CurationWorkspaceLaunchAvailability> {
  const existingSessionId = await findExistingCurationSessionId(target)
  if (existingSessionId) {
    return {
      existingSessionId,
      canBootstrap: true,
    }
  }

  return {
    existingSessionId: null,
    canBootstrap: await canBootstrapCurationSession(target),
  }
}

async function bootstrapCurationSession(
  target: CurationWorkspaceLaunchTarget
): Promise<string> {
  assertWorkspaceTarget(target)

  if (!target.documentId) {
    throw new Error('Bootstrapping a curation workspace requires a document target.')
  }

  const response = await fetch(
    `/api/curation-workspace/documents/${encodeURIComponent(target.documentId)}/bootstrap`,
    {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(buildBootstrapRequest(target)),
    }
  )

  if (!response.ok) {
    const { code } = await readCurationApiErrorWithCode(response)
    if (response.status === 409 && code === RESULT_QUOTES_REMOVED_FILE_ERROR_CODE) {
      throw new CurationWorkspaceRequestError(
        409,
        LIBRARY_REMOVE_TEXT.reviewAndCurateAfterRemoval,
        RESULT_QUOTES_REMOVED_FILE_ERROR_CODE,
      )
    }
    if (response.status === 404) {
      throw new CurationWorkspaceRequestError(
        404,
        'No prepared curation session is available for this document.',
        code,
      )
    }
    throw new CurationWorkspaceRequestError(
      response.status,
      'Could not open the curation workspace.',
      code,
    )
  }

  const payload = await response.json() as CurationDocumentBootstrapResponse
  return payload.session.session_id
}

export async function resolveCurationWorkspaceSessionId(
  target: CurationWorkspaceLaunchTarget
): Promise<string> {
  if (target.sessionId) {
    return target.sessionId
  }

  const existingSessionId = await findExistingCurationSessionId(target)
  if (existingSessionId) {
    return existingSessionId
  }

  return bootstrapCurationSession(target)
}

export async function openCurationWorkspace(
  options: OpenCurationWorkspaceOptions
): Promise<string> {
  const { navigate, ...target } = options
  const sessionId = await resolveCurationWorkspaceSessionId(target)
  const queueFlowRunId = target.queueFlowRunId?.trim() || null
  if (queueFlowRunId) {
    navigate(`/curation/${sessionId}?flow_run_id=${encodeURIComponent(queueFlowRunId)}`, {
      state: buildCurationQueueNavigationState({
        filters: { flow_run_id: queueFlowRunId },
        sort_by: 'prepared_at',
        sort_direction: 'desc',
      }),
    })
  } else {
    navigate(`/curation/${sessionId}`)
  }
  return sessionId
}
