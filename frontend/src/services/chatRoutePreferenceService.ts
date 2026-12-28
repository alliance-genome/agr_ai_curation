export type ChatRouteMode = 'automatic' | 'agent' | 'flow'

export interface ChatRouteTarget {
  id: string
  kind: Exclude<ChatRouteMode, 'automatic'>
  display_name: string
  description: string | null
  category: string | null
  available: boolean
}

export type ChatRoutePreference =
  | {
      mode: 'automatic'
      agent_id: null
      flow_id: null
      status: 'available'
      target: null
    }
  | {
      mode: 'agent'
      agent_id: string
      flow_id: null
      status: 'available' | 'unavailable'
      target: ChatRouteTarget
    }
  | {
      mode: 'flow'
      agent_id: null
      flow_id: string
      status: 'available' | 'unavailable'
      target: ChatRouteTarget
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

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID_PATTERN.test(value)
}

function isChatRouteMode(value: unknown): value is ChatRouteMode {
  return value === 'automatic' || value === 'agent' || value === 'flow'
}

function isChatRouteTargetKind(value: unknown): value is ChatRouteTarget['kind'] {
  return value === 'agent' || value === 'flow'
}

function isChatRouteStatus(value: unknown): value is ChatRoutePreference['status'] {
  return value === 'available' || value === 'unavailable'
}

function parseChatRouteTarget(value: unknown): ChatRouteTarget | null {
  if (!isPlainObject(value)) {
    return null
  }
  const { id, kind, display_name, description, category, available } = value
  if (
    !isChatRouteTargetKind(kind)
    || !isNonEmptyString(id)
    || (kind === 'flow' && !isUuid(id))
    || !isNonEmptyString(display_name)
    || !isNullableString(description)
    || !isNullableString(category)
    || typeof available !== 'boolean'
  ) {
    return null
  }
  return {
    id,
    kind,
    display_name,
    description,
    category,
    available,
  }
}

function parseChatRoutePreference(value: unknown): ChatRoutePreference | null {
  if (!isPlainObject(value)) {
    return null
  }
  const { mode, agent_id, flow_id, status, target } = value
  if (
    !isChatRouteMode(mode)
    || !isNullableString(agent_id)
    || !isNullableString(flow_id)
    || !isChatRouteStatus(status)
  ) {
    return null
  }

  if (mode === 'automatic') {
    if (
      agent_id !== null
      || flow_id !== null
      || status !== 'available'
      || target !== null
    ) {
      return null
    }
    return {
      mode: 'automatic',
      agent_id: null,
      flow_id: null,
      status: 'available',
      target: null,
    }
  }

  const parsedTarget = parseChatRouteTarget(target)
  if (parsedTarget === null) {
    return null
  }

  if (mode === 'agent') {
    if (
      !isNonEmptyString(agent_id)
      || flow_id !== null
      || parsedTarget.kind !== 'agent'
      || parsedTarget.id !== agent_id
      || parsedTarget.available !== (status === 'available')
    ) {
      return null
    }
    return {
      mode: 'agent',
      agent_id,
      flow_id: null,
      status,
      target: parsedTarget,
    }
  }

  if (
    agent_id !== null
    || !isUuid(flow_id)
    || parsedTarget.kind !== 'flow'
    || parsedTarget.id !== flow_id
    || parsedTarget.available !== (status === 'available')
  ) {
    return null
  }
  return {
    mode: 'flow',
    agent_id: null,
    flow_id,
    status,
    target: parsedTarget,
  }
}

function parseAutomaticChatRoutePreference(value: unknown): ChatRoutePreference | null {
  const parsed = parseChatRoutePreference(value)
  return parsed !== null && parsed.mode === 'automatic' ? parsed : null
}

function parseChatRouteTargetsResponse(value: unknown): ChatRouteTargetsResponse | null {
  if (!isPlainObject(value) || !Array.isArray(value.targets)) {
    return null
  }
  const parsedTargets: ChatRouteTarget[] = []
  for (const item of value.targets) {
    const parsedTarget = parseChatRouteTarget(item)
    if (parsedTarget === null) {
      return null
    }
    parsedTargets.push(parsedTarget)
  }
  return { targets: parsedTargets }
}

async function readResponse<T>(
  response: Response,
  message: string,
  parse: (payload: unknown) => T | null,
): Promise<T> {
  if (!response.ok) {
    throw new ChatRoutePreferenceApiError(message, response.status)
  }
  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    throw new ChatRoutePreferenceApiError(message, response.status)
  }
  const parsed = parse(payload)
  if (parsed === null) {
    throw new ChatRoutePreferenceApiError(message, response.status)
  }
  return parsed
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
    const result = await readResponse(
      response,
      'Could not load your chat default.',
      parseChatRoutePreference,
    )
    // Typed API response validation in readResponse superseded silent mode-check defaulting.
    if (activeAuthGeneration === requestGeneration && scope.version === requestVersion) {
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
  const result = await readResponse(
    response,
    'Could not load chat default choices.',
    parseChatRouteTargetsResponse,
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
  const result = await readResponse(
    response,
    "We couldn't save your chat default.",
    parseChatRoutePreference,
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
  const result = await readResponse(
    response,
    "We couldn't clear your chat default.",
    parseAutomaticChatRoutePreference,
  )
  if (activeAuthGeneration === requestGeneration) {
    publishChatRoutePreference(userId, result)
  }
  return result
}
