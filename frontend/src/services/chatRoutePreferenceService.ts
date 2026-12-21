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

const preferenceListeners = new Set<ChatRoutePreferenceListener>()
let preferenceVersion = 0
let inFlightPreferenceFetch: Promise<ChatRoutePreference> | null = null

export function getChatRoutePreferenceVersion(): number {
  return preferenceVersion
}

export function subscribeChatRoutePreference(
  listener: ChatRoutePreferenceListener,
): () => void {
  preferenceListeners.add(listener)
  return () => {
    preferenceListeners.delete(listener)
  }
}

function notifyChatRoutePreferenceListeners(
  preference: ChatRoutePreference,
  source: ChatRoutePreferenceUpdateSource,
): void {
  for (const listener of preferenceListeners) {
    listener(preference, source)
  }
}

export function publishChatRoutePreference(preference: ChatRoutePreference): void {
  inFlightPreferenceFetch = null
  preferenceVersion += 1
  notifyChatRoutePreferenceListeners(preference, 'mutation')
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

export function fetchChatRoutePreference(): Promise<ChatRoutePreference> {
  if (inFlightPreferenceFetch !== null) {
    return inFlightPreferenceFetch
  }
  const requestVersion = preferenceVersion
  const request = (async () => {
    const response = await fetch(PREFERENCE_URL, { credentials: 'include' })
    const result = await readResponse<ChatRoutePreference>(
      response,
      'Could not load your chat default.',
    )
    if (
      preferenceVersion === requestVersion
      && (result.mode === 'automatic' || result.mode === 'agent' || result.mode === 'flow')
    ) {
      notifyChatRoutePreferenceListeners(result, 'read')
    }
    return result
  })()
  inFlightPreferenceFetch = request
  const clearInFlight = () => {
    if (inFlightPreferenceFetch === request) {
      inFlightPreferenceFetch = null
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
  update: ChatRoutePreferenceUpdate,
): Promise<ChatRoutePreference> {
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
  publishChatRoutePreference(result)
  return result
}

export async function clearChatRoutePreference(): Promise<ChatRoutePreference> {
  const response = await fetch(PREFERENCE_URL, {
    method: 'DELETE',
    credentials: 'include',
  })
  const result = await readResponse<ChatRoutePreference>(
    response,
    "We couldn't clear your chat default.",
  )
  publishChatRoutePreference(result)
  return result
}
