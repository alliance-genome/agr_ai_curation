import { useMutation, useQuery } from '@tanstack/react-query'

import type {
  CurationNextSessionRequest,
  CurationNextSessionResponse,
  CurationQueueContext,
} from '../types'
import { readCurationApiError } from './api'
import { buildCurationSessionFilterQueryParams } from './curationSessionQueryParams'

export type CurationQueueNavigationRequest = Pick<
  CurationNextSessionRequest,
  'filters' | 'sort_by' | 'sort_direction'
>

export interface CurationInventoryReturnState {
  href: string
  scrollTop: number
  sessionId?: string | null
  expandedFlowRunId?: string | null
  flowRunPage?: number | null
}

export interface CurationInventoryBackLocationState {
  inventoryReturn: CurationInventoryReturnState
}

export interface CurationQueueNavigationState {
  queueRequest: CurationQueueNavigationRequest
  queueContext?: CurationQueueContext | null
  inventoryReturn?: CurationInventoryReturnState | null
}

const INVENTORY_RETURN_STORAGE_KEY = 'curation:inventory-return-state'

export function isSafeCurationInventoryHref(value: unknown): value is string {
  if (typeof value !== 'string') {
    return false
  }
  return value === '/curation' || value.startsWith('/curation?')
}

function normalizePositiveInteger(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 1) {
    return null
  }
  return value
}

export function normalizeCurationInventoryReturnState(
  value: unknown,
): CurationInventoryReturnState | null {
  if (!value || typeof value !== 'object') {
    return null
  }

  const candidate = value as Record<string, unknown>
  if (!isSafeCurationInventoryHref(candidate.href)) {
    return null
  }

  const rawScrollTop = candidate.scrollTop
  const scrollTop =
    typeof rawScrollTop === 'number' && Number.isFinite(rawScrollTop) && rawScrollTop >= 0
      ? rawScrollTop
      : 0

  const sessionId =
    typeof candidate.sessionId === 'string' && candidate.sessionId.trim()
      ? candidate.sessionId.trim()
      : null
  const expandedFlowRunId =
    typeof candidate.expandedFlowRunId === 'string' && candidate.expandedFlowRunId.trim()
      ? candidate.expandedFlowRunId.trim()
      : null
  const flowRunPage = expandedFlowRunId
    ? normalizePositiveInteger(candidate.flowRunPage)
    : null

  return {
    href: candidate.href,
    scrollTop,
    sessionId,
    expandedFlowRunId,
    flowRunPage,
  }
}

export function buildCurationInventoryBackState(
  inventoryReturn: CurationInventoryReturnState,
): CurationInventoryBackLocationState {
  return {
    inventoryReturn,
  }
}

export function readCurationInventoryBackState(
  value: unknown,
): CurationInventoryReturnState | null {
  if (!value || typeof value !== 'object' || !('inventoryReturn' in value)) {
    return null
  }

  return normalizeCurationInventoryReturnState(
    (value as { inventoryReturn?: unknown }).inventoryReturn,
  )
}

export function saveCurationInventoryReturnSnapshot(
  inventoryReturn: CurationInventoryReturnState,
): void {
  const normalized = normalizeCurationInventoryReturnState(inventoryReturn)
  if (!normalized || typeof window === 'undefined') {
    return
  }

  try {
    window.sessionStorage.setItem(
      INVENTORY_RETURN_STORAGE_KEY,
      JSON.stringify(normalized),
    )
  } catch {
    // Ignore storage quota / privacy mode errors; router state still carries return context.
  }
}

export function readCurationInventoryReturnSnapshot(
  expectedHref: string,
): CurationInventoryReturnState | null {
  if (!isSafeCurationInventoryHref(expectedHref) || typeof window === 'undefined') {
    return null
  }

  try {
    const raw = window.sessionStorage.getItem(INVENTORY_RETURN_STORAGE_KEY)
    if (!raw) {
      return null
    }
    const parsed = normalizeCurationInventoryReturnState(JSON.parse(raw))
    if (!parsed || parsed.href !== expectedHref) {
      return null
    }
    return parsed
  } catch {
    return null
  }
}

export function clearCurationInventoryReturnSnapshot(): void {
  if (typeof window === 'undefined') {
    return
  }

  try {
    window.sessionStorage.removeItem(INVENTORY_RETURN_STORAGE_KEY)
  } catch {
    // Ignore storage errors.
  }
}

export function buildCurationQueueNavigationState(
  queueRequest: CurationQueueNavigationRequest,
  queueContext?: CurationQueueContext | null,
  inventoryReturn?: CurationInventoryReturnState | null,
): CurationQueueNavigationState {
  const normalizedReturn = normalizeCurationInventoryReturnState(inventoryReturn)
  return {
    queueRequest,
    queueContext: queueContext ?? null,
    ...(normalizedReturn ? { inventoryReturn: normalizedReturn } : {}),
  }
}

export function buildCurationQueueNavigationStateFromContext(
  queueContext: CurationQueueContext,
  inventoryReturn?: CurationInventoryReturnState | null,
): CurationQueueNavigationState {
  return buildCurationQueueNavigationState(
    {
      filters: queueContext.filters,
      sort_by: queueContext.sort_by,
      sort_direction: queueContext.sort_direction,
    },
    queueContext,
    inventoryReturn,
  )
}

export function readCurationQueueNavigationState(
  value: unknown,
): CurationQueueNavigationState | null {
  if (!value || typeof value !== 'object' || !('queueRequest' in value)) {
    return null
  }

  const state = value as CurationQueueNavigationState
  if (!state.queueRequest || typeof state.queueRequest !== 'object') {
    return null
  }

  const normalizedReturn = normalizeCurationInventoryReturnState(state.inventoryReturn)

  return {
    queueRequest: {
      filters: state.queueRequest.filters,
      sort_by: state.queueRequest.sort_by,
      sort_direction: state.queueRequest.sort_direction,
    },
    queueContext: state.queueContext ?? null,
    ...(normalizedReturn ? { inventoryReturn: normalizedReturn } : {}),
  }
}

export function buildCurationNextSessionQueryParams(
  request: CurationNextSessionRequest,
): URLSearchParams {
  const params = buildCurationSessionFilterQueryParams(request.filters)

  if (request.current_session_id) {
    params.set('current_session_id', request.current_session_id)
  }

  if (request.direction) {
    params.set('direction', request.direction)
  }

  if (request.sort_by) {
    params.set('sort_by', request.sort_by)
  }

  if (request.sort_direction) {
    params.set('sort_direction', request.sort_direction)
  }

  return params
}

export async function fetchCurationNextSession(
  request: CurationNextSessionRequest,
): Promise<CurationNextSessionResponse> {
  const params = buildCurationNextSessionQueryParams(request)
  const query = params.toString()
  const response = await fetch(
    `/api/curation-workspace/sessions/next${query ? `?${query}` : ''}`,
    {
      credentials: 'include',
    },
  )

  if (!response.ok) {
    throw new Error(await readCurationApiError(response))
  }

  return response.json() as Promise<CurationNextSessionResponse>
}

export function useCurationNextSessionQuery(
  request: CurationNextSessionRequest,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: ['curation-next-session', request],
    queryFn: () => fetchCurationNextSession(request),
    enabled: options?.enabled ?? true,
  })
}

export function useCurationNextSessionMutation() {
  return useMutation({
    mutationFn: fetchCurationNextSession,
  })
}
