export type ChatRouteMode = 'automatic' | 'agent' | 'flow'

export interface ChatRouteTarget {
  id: string
  kind: Exclude<ChatRouteMode, 'automatic'>
  display_name: string
  description: string | null
  category: string | null
  available: boolean
}

export interface ChatRoutePreference {
  mode: ChatRouteMode
  agent_id: string | null
  flow_id: string | null
  status: 'available' | 'unavailable'
  target: ChatRouteTarget | null
}

export interface ChatRouteTargetsResponse {
  targets: ChatRouteTarget[]
}

export type ChatRoutePreferenceUpdate =
  | { mode: 'agent'; agent_id: string; flow_id: null }
  | { mode: 'flow'; agent_id: null; flow_id: string }

const PREFERENCE_URL = '/api/users/me/chat-route-preference'
const TARGETS_URL = '/api/users/me/chat-route-targets'

export type ChatRoutePreferenceUpdateSource = 'read' | 'mutation'

type ChatRoutePreferenceListener = (
  preference: ChatRoutePreference,
  source: ChatRoutePreferenceUpdateSource,
) => void

interface ChatRoutePreferenceScope {
  version: number
  inFlightFetch: Promise<ChatRoutePreference> | null
  listeners: Set<ChatRoutePreferenceListener>
}

let activeAuthGeneration = 0
let versionCounter = 0
const preferenceScopes = new Map<string, ChatRoutePreferenceScope>()

function getPreferenceScope(userId: string): ChatRoutePreferenceScope {
  let scope = preferenceScopes.get(userId)
  if (!scope) {
    scope = {
      version: versionCounter,
      inFlightFetch: null,
      listeners: new Set(),
    }
    preferenceScopes.set(userId, scope)
  }
  return scope
}

export function getChatRoutePreferenceAuthGeneration(): number {
  return activeAuthGeneration
}

export function resetChatRoutePreferenceState(): void {
  activeAuthGeneration += 1
  versionCounter += 1
  preferenceScopes.clear()
}

export function getChatRoutePreferenceVersion(userId: string): number {
  return getPreferenceScope(userId).version
}

export function subscribeChatRoutePreference(
  userId: string,
  listener: ChatRoutePreferenceListener,
): () => void {
  const scope = getPreferenceScope(userId)
  scope.listeners.add(listener)
  return () => {
    scope.listeners.delete(listener)
  }
}

function notifyChatRoutePreferenceListeners(
  scope: ChatRoutePreferenceScope,
  preference: ChatRoutePreference,
  source: ChatRoutePreferenceUpdateSource,
): void {
  for (const listener of scope.listeners) {
    listener(preference, source)
  }
}

export function publishChatRoutePreference(
  userId: string,
  preference: ChatRoutePreference,
): void {
  const scope = getPreferenceScope(userId)
  scope.inFlightFetch = null
  versionCounter += 1
  scope.version = versionCounter
  notifyChatRoutePreferenceListeners(scope, preference, 'mutation')
}

export class ChatRoutePreferenceApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
    this.name = 'ChatRoutePreferenceApiError'
  }
}

async function readResponse<T>(response: Response, message: string): Promise<T> {
  if (!response.ok) {
    throw new ChatRoutePreferenceApiError(message, response.status)
  }
  return response.json()
}

export function fetchChatRoutePreference(userId: string): Promise<ChatRoutePreference> {
  const scope = getPreferenceScope(userId)
  if (scope.inFlightFetch !== null) {
    return scope.inFlightFetch
  }
  const requestGeneration = activeAuthGeneration
  const requestVersion = scope.version
  const request = (async () => {
    const response = await fetch(PREFERENCE_URL, { credentials: 'include' })
    const result = await readResponse<ChatRoutePreference>(
      response,
      'Could not load your chat default.',
    )
    if (
      activeAuthGeneration === requestGeneration
      && scope.version === requestVersion
      && (result.mode === 'automatic' || result.mode === 'agent' || result.mode === 'flow')
    ) {
      notifyChatRoutePreferenceListeners(scope, result, 'read')
    }
    return result
  })()
  scope.inFlightFetch = request
  const clearInFlight = () => {
    if (scope.inFlightFetch === request) {
      scope.inFlightFetch = null
    }
  }
  request.then(clearInFlight, clearInFlight)
  return request
}

export async function fetchChatRouteTargets(): Promise<ChatRouteTarget[]> {
  const response = await fetch(TARGETS_URL, { credentials: 'include' })
  const result = await readResponse<ChatRouteTargetsResponse>(
    response,
    'Could not load chat default choices.',
  )
  return result.targets
}

export async function saveChatRoutePreference(
  userId: string,
  update: ChatRoutePreferenceUpdate,
): Promise<ChatRoutePreference> {
  const requestGeneration = activeAuthGeneration
  const response = await fetch(PREFERENCE_URL, {
    method: 'PUT',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  })
  const result = await readResponse<ChatRoutePreference>(
    response,
    "We couldn't save your chat default.",
  )
  if (activeAuthGeneration === requestGeneration) {
    publishChatRoutePreference(userId, result)
  }
  return result
}

export async function clearChatRoutePreference(
  userId: string,
): Promise<ChatRoutePreference> {
  const requestGeneration = activeAuthGeneration
  const response = await fetch(PREFERENCE_URL, {
    method: 'DELETE',
    credentials: 'include',
  })
  const result = await readResponse<ChatRoutePreference>(
    response,
    "We couldn't clear your chat default.",
  )
  if (activeAuthGeneration === requestGeneration) {
    publishChatRoutePreference(userId, result)
  }
  return result
}
