import { isEvidenceRecord } from '@/features/curation/evidenceRecordGuard'
import { readCurationApiError } from '@/features/curation/services/api'
import { normalizeChatHistoryValue } from '@/lib/chatHistoryNormalization'
import {
  extractCurationHandoffFromHistoryPayload,
  type CurationHandoffInfo,
} from '@/components/Chat/CurationHandoffCard'
import type { FileInfo } from '@/components/Chat/FileDownloadCard'
import { type OutputSetAsideNotice, readChatSetAsideNotice, readOutputSetAside } from '@/features/curation/setAside/setAsideSummary'
import type { EvidenceRecord } from '@/features/curation/types'
import type { FlowStepEvidenceDetails } from '@/types/AuditEvent'

export type PersistedChatHistoryKind = 'assistant_chat' | 'agent_studio'
export type ChatHistoryListKind = PersistedChatHistoryKind | 'all'

export const ALL_CHAT_HISTORY_KIND: ChatHistoryListKind = 'all'
export const ASSISTANT_CHAT_HISTORY_KIND: PersistedChatHistoryKind = 'assistant_chat'
export const AGENT_STUDIO_CHAT_HISTORY_KIND: PersistedChatHistoryKind = 'agent_studio'

export interface ChatHistoryActiveDocument {
  id: string
  filename?: string | null
  chunk_count?: number | null
  vector_count?: number | null
  metadata?: Record<string, unknown> | null
}

export interface ChatHistorySessionSummary {
  session_id: string
  chat_kind: PersistedChatHistoryKind
  title?: string | null
  active_document_id?: string | null
  reading_customized?: boolean
  reading_document_id?: string | null
  reading_file_ids?: string[] | null
  created_at: string
  updated_at: string
  last_message_at?: string | null
  recent_activity_at: string
}

export interface ReadingChangedNoticeFile {
  fileId: string
  displayName: string
  role: 'main' | 'supplement'
}

export interface ReadingChangedNotice {
  documentId: string | null
  readingCustomized: boolean
  readingFileIds: string[] | null
  files: ReadingChangedNoticeFile[]
}

export interface ChatHistoryMessage {
  message_id: string
  session_id: string
  chat_kind: PersistedChatHistoryKind
  turn_id?: string | null
  role: string
  message_type: string
  content: string
  payload_json?: Record<string, unknown> | unknown[] | null
  trace_id?: string | null
  created_at: string
}

export type RestorableChatMessageRole = 'user' | 'assistant' | 'flow'

export interface RestorableChatMessage {
  id?: string
  role: RestorableChatMessageRole
  terminalState?: 'turn_failed' | 'turn_interrupted'
  validationReviewSnapshot?: boolean
  validationReview?: { pending_count: number; results: { result_ref: string; ready: boolean; episode_id: string }[] }
  terminalMessage?: string
  content: string
  timestamp: string
  traceIds?: string[]
  turnId?: string
  type?: 'text' | 'file_download' | 'reading_changed'
  fileData?: FileInfo
  readingNotice?: ReadingChangedNotice
  flowStepEvidence?: FlowStepEvidenceDetails
  evidenceRecords?: EvidenceRecord[]
  evidenceCurationSupported?: boolean | null
  evidenceCurationAdapterKey?: string | null
  setAsideNotices?: OutputSetAsideNotice[]
  curationHandoff?: CurationHandoffInfo
  isExplicitFlowSummary?: boolean
}

export interface ChatHistoryListRequest {
  chatKind: ChatHistoryListKind
  limit?: number
  cursor?: string | null
  query?: string | null
  documentId?: string | null
}

export interface ChatHistoryListResponse {
  chat_kind: ChatHistoryListKind
  total_sessions: number
  limit: number
  query?: string | null
  document_id?: string | null
  next_cursor?: string | null
  sessions: ChatHistorySessionSummary[]
}

export interface ChatHistoryDetailRequest {
  sessionId: string
  chatKind?: ChatHistoryListKind
  messageLimit?: number
  messageCursor?: string | null
  signal?: AbortSignal
}

export interface ChatHistoryDetailResponse {
  session: ChatHistorySessionSummary
  active_document?: ChatHistoryActiveDocument | null
  messages: ChatHistoryMessage[]
  message_limit: number
  next_message_cursor?: string | null
}

export interface RenameChatSessionRequest {
  sessionId: string
  title: string
}

export interface RenameChatSessionResponse {
  session: ChatHistorySessionSummary
}

export type UpdateChatSessionReadingFilesRequest =
  | {
      sessionId: string
      readingCustomized: true
      readingFileIds: string[]
      documentId: string
      recordNotice?: boolean
    }
  | {
      sessionId: string
      readingCustomized: false
      readingFileIds?: null
      documentId?: string | null
      recordNotice?: boolean
    }

export interface UpdateChatSessionReadingFilesResponse {
  session: ChatHistorySessionSummary
  notice_message?: ChatHistoryMessage | null
}

export interface DeleteChatSessionRequest {
  sessionId: string
}

export interface BulkDeleteChatSessionsRequest {
  sessionIds: string[]
}

export interface BulkDeleteChatSessionsResponse {
  requested_count: number
  deleted_count: number
  deleted_session_ids: string[]
}

interface ChatHistoryFetchOptions {
  expectJson?: boolean
}

export interface EvidenceCurationSupport {
  supported: boolean
  adapterKey: string | null
}

interface RestorableChatMessageOptions {
  onUnknownRole?: 'skip' | 'throw'
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function readString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value : null
}

function readNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}


function extractEvidenceRecords(value: unknown): EvidenceRecord[] {
  if (!Array.isArray(value)) {
    return []
  }

  return value.filter(isEvidenceRecord)
}

function extractPayloadRecords(
  payload: Record<string, unknown> | null,
): Array<Record<string, unknown>> {
  if (!payload) {
    return []
  }

  const records = [payload]
  const nestedValues = [payload.details, payload.data, payload.file, payload.fileData]

  nestedValues.forEach((value) => {
    if (isRecord(value)) {
      records.push(value)
    }
  })

  return records
}

function extractFileData(payload: Record<string, unknown> | null): FileInfo | null {
  for (const candidate of extractPayloadRecords(payload)) {
    const fileId = readString(candidate.file_id)
    const filename = readString(candidate.filename)
    const format = readString(candidate.format)
    const downloadUrl = readString(candidate.download_url)

    if (!fileId || !filename || !format || !downloadUrl) {
      continue
    }

    return {
      file_id: fileId,
      filename,
      format,
      download_url: downloadUrl,
      size_bytes: readNumber(candidate.size_bytes) ?? undefined,
      mime_type: readString(candidate.mime_type) ?? undefined,
      created_at: readString(candidate.created_at) ?? undefined,
      formatter_node_id: readString(candidate.formatter_node_id) ?? undefined,
      flow_run_id: readString(candidate.flow_run_id) ?? undefined,
      document_id: readString(candidate.document_id) ?? undefined,
      set_aside: readOutputSetAside(candidate.set_aside) ?? undefined,
    }
  }

  return null
}

function extractFlowStepEvidence(payload: Record<string, unknown> | null): FlowStepEvidenceDetails | null {
  for (const candidate of extractPayloadRecords(payload)) {
    const flowId = readString(candidate.flow_id)
    const flowName = readString(candidate.flow_name)
    const flowRunId = readString(candidate.flow_run_id)
    const step = readNumber(candidate.step)
    const evidenceCount = readNumber(candidate.evidence_count)
    const totalEvidenceRecords = readNumber(candidate.total_evidence_records)

    if (!flowId || !flowName || !flowRunId || step == null || evidenceCount == null || totalEvidenceRecords == null) {
      continue
    }

    return {
      flow_id: flowId,
      flow_name: flowName,
      flow_run_id: flowRunId,
      step,
      tool_name: readString(candidate.tool_name),
      agent_id: readString(candidate.agent_id),
      agent_name: readString(candidate.agent_name),
      evidence_records: extractEvidenceRecords(candidate.evidence_records),
      evidence_count: evidenceCount,
      total_evidence_records: totalEvidenceRecords,
    }
  }

  return null
}

export function extractEvidenceCurationSupport(value: unknown): EvidenceCurationSupport | null {
  if (!isRecord(value) || typeof value.curation_supported !== 'boolean') {
    return null
  }

  const adapterKey = typeof value.curation_adapter_key === 'string'
    && value.curation_adapter_key.trim().length > 0
    ? value.curation_adapter_key.trim()
    : null

  return {
    supported: value.curation_supported,
    adapterKey,
  }
}

function extractReadingChangedNotice(
  payload: Record<string, unknown> | null,
): ReadingChangedNotice | undefined {
  if (!payload || typeof payload.reading_customized !== 'boolean') {
    return undefined
  }

  const readingFileIds = Array.isArray(payload.reading_file_ids)
    ? payload.reading_file_ids.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : null

  const files: ReadingChangedNoticeFile[] = Array.isArray(payload.files)
    ? payload.files.flatMap((entry) => {
        if (!isRecord(entry)) {
          return []
        }
        const fileId = readString(entry.file_id)
        const displayName = typeof entry.display_name === 'string' ? entry.display_name : null
        const role = entry.role === 'main' || entry.role === 'supplement' ? entry.role : null
        if (!fileId || displayName === null || !role) {
          return []
        }
        return [{ fileId, displayName, role }]
      })
    : []

  return {
    documentId: readString(payload.document_id),
    readingCustomized: payload.reading_customized,
    readingFileIds,
    files,
  }
}

function toRestorableRole(
  message: ChatHistoryMessage,
  options: RestorableChatMessageOptions,
): RestorableChatMessageRole | null {
  if (message.message_type === 'file_download' || message.message_type === 'reading_changed') {
    return 'assistant'
  }

  if (message.message_type === 'flow_step_evidence') {
    return 'flow'
  }

  if (message.role === 'user' || message.role === 'assistant' || message.role === 'flow') {
    return message.role
  }

  if (options.onUnknownRole === 'throw') {
    throw new Error(`Unknown transcript message role: ${message.role}`)
  }

  return null
}

function buildRestorableChatMessageBase(
  message: ChatHistoryMessage,
  role: RestorableChatMessageRole,
): RestorableChatMessage {
  return {
    id: message.message_id,
    role,
    content: message.content,
    timestamp: message.created_at,
    traceIds: message.trace_id ? [message.trace_id] : undefined,
    turnId: message.turn_id ?? undefined,
  }
}

function toRestorableChatMessage(
  message: ChatHistoryMessage,
  options: RestorableChatMessageOptions = {},
): RestorableChatMessage | null {
  const role = toRestorableRole(message, options)
  if (!role) {
    return null
  }

  const baseMessage = buildRestorableChatMessageBase(message, role)
  const payload = isRecord(message.payload_json) ? message.payload_json : null

  if (message.message_type === 'reading_changed') {
    return {
      ...baseMessage,
      role: 'assistant',
      type: 'reading_changed',
      readingNotice: extractReadingChangedNotice(payload),
    }
  }

  const fileData = extractFileData(payload)

  if (message.message_type === 'file_download' && fileData) {
    return {
      ...baseMessage,
      role: 'assistant',
      type: 'file_download',
      fileData,
    }
  }

  const flowStepEvidence = extractFlowStepEvidence(payload)
  if ((message.message_type === 'flow_step_evidence' || role === 'flow') && flowStepEvidence) {
    return {
      ...baseMessage,
      role: 'flow',
      flowStepEvidence,
      evidenceRecords: flowStepEvidence.evidence_records,
    }
  }

  const evidenceRecords = extractEvidenceRecords(payload?.evidence_records)
  const curationSupport = extractEvidenceCurationSupport(payload)
  const curationHandoff = extractCurationHandoffFromHistoryPayload(payload)

  const notices: OutputSetAsideNotice[] = []
  if (Array.isArray(payload?.set_aside_notices)) {
    for (const table of payload.set_aside_notices) {
      if (!isRecord(table) || typeof table.content_end_utf16 !== 'number') continue
      const notice = readChatSetAsideNotice(table)
      if (notice) notices.push({ ...notice, contentEnd: table.content_end_utf16 })
    }
  }
  return {
    ...baseMessage,
    type: 'text',
    ...(notices.length ? { setAsideNotices: notices } : {}),
    ...(curationHandoff ? { curationHandoff } : {}),
    ...(message.message_type === 'flow_summary' ? { isExplicitFlowSummary: true } : {}),
    ...(role === 'assistant' && isRecord(payload?.validation_review)
      && typeof payload.validation_review.pending_count === 'number'
      && Array.isArray(payload.validation_review.results)
      ? { validationReview: payload.validation_review as unknown as NonNullable<RestorableChatMessage['validationReview']>, validationReviewSnapshot: true }
      : {}),
    ...(role === 'assistant' && (payload?.terminal_state === 'turn_failed' || payload?.terminal_state === 'turn_interrupted')
      ? { terminalState: payload.terminal_state, terminalMessage: readString(payload.terminal_message) ?? message.content }
      : {}),
    evidenceRecords: evidenceRecords.length > 0 ? evidenceRecords : undefined,
    evidenceCurationSupported: curationSupport?.supported,
    evidenceCurationAdapterKey: curationSupport?.adapterKey ?? undefined,
  }
}

export function buildRestorableChatMessages(
  messages: ChatHistoryMessage[],
  options: RestorableChatMessageOptions = {},
): RestorableChatMessage[] {
  return messages.flatMap((message) => {
    const restorableMessage = toRestorableChatMessage(message, options)
    return restorableMessage ? [restorableMessage] : []
  })
}

function encodeSessionId(sessionId: string): string {
  return encodeURIComponent(sessionId.trim())
}

async function fetchChatHistoryJson<T>(
  path: string,
  init?: RequestInit,
  options: ChatHistoryFetchOptions = {},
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
    throw new Error(await readCurationApiError(response))
  }

  if (options.expectJson === false || response.status === 204) {
    return undefined as T
  }

  return response.json() as Promise<T>
}

export function buildChatHistoryListQueryParams(
  request: ChatHistoryListRequest,
): URLSearchParams {
  const params = new URLSearchParams()
  params.set('chat_kind', request.chatKind)

  if (typeof request.limit === 'number') {
    params.set('limit', String(request.limit))
  }

  const cursor = normalizeChatHistoryValue(request.cursor)
  if (cursor) {
    params.set('cursor', cursor)
  }

  const query = normalizeChatHistoryValue(request.query)
  if (query) {
    params.set('query', query)
  }

  const documentId = normalizeChatHistoryValue(request.documentId)
  if (documentId) {
    params.set('document_id', documentId)
  }

  return params
}

export function buildChatHistoryDetailQueryParams(
  request: ChatHistoryDetailRequest,
): URLSearchParams {
  const params = new URLSearchParams()

  if (request.chatKind) {
    params.set('chat_kind', request.chatKind)
  }

  if (typeof request.messageLimit === 'number') {
    params.set('message_limit', String(request.messageLimit))
  }

  const messageCursor = normalizeChatHistoryValue(request.messageCursor)
  if (messageCursor) {
    params.set('message_cursor', messageCursor)
  }

  return params
}

export async function fetchChatHistoryList(
  request: ChatHistoryListRequest,
): Promise<ChatHistoryListResponse> {
  const params = buildChatHistoryListQueryParams(request)
  const query = params.toString()

  return fetchChatHistoryJson<ChatHistoryListResponse>(
    `/api/chat/history${query ? `?${query}` : ''}`,
  )
}

export async function fetchChatHistoryDetail(
  request: ChatHistoryDetailRequest,
): Promise<ChatHistoryDetailResponse> {
  const params = buildChatHistoryDetailQueryParams(request)
  const query = params.toString()

  return fetchChatHistoryJson<ChatHistoryDetailResponse>(
    `/api/chat/history/${encodeSessionId(request.sessionId)}${query ? `?${query}` : ''}`,
    { signal: request.signal },
  )
}

export async function renameChatSession(
  request: RenameChatSessionRequest,
): Promise<RenameChatSessionResponse> {
  return fetchChatHistoryJson<RenameChatSessionResponse>(
    `/api/chat/session/${encodeSessionId(request.sessionId)}`,
    {
      method: 'PATCH',
      body: JSON.stringify({ title: request.title }),
    },
  )
}

export async function updateChatSessionReadingFiles(
  request: UpdateChatSessionReadingFilesRequest,
): Promise<UpdateChatSessionReadingFilesResponse> {
  const body: Record<string, unknown> = request.readingCustomized
    ? {
        reading_customized: true,
        reading_file_ids: request.readingFileIds,
        document_id: request.documentId,
        record_notice: Boolean(request.recordNotice),
      }
    : {
        reading_customized: false,
        reading_file_ids: null,
        record_notice: Boolean(request.recordNotice),
      }

  return fetchChatHistoryJson<UpdateChatSessionReadingFilesResponse>(
    `/api/chat/session/${encodeSessionId(request.sessionId)}/reading-files`,
    {
      method: 'PATCH',
      body: JSON.stringify(body),
    },
  )
}

export async function deleteChatSession(
  request: DeleteChatSessionRequest,
): Promise<void> {
  return fetchChatHistoryJson<void>(
    `/api/chat/session/${encodeSessionId(request.sessionId)}`,
    {
      method: 'DELETE',
    },
    { expectJson: false },
  )
}

export async function bulkDeleteChatSessions(
  request: BulkDeleteChatSessionsRequest,
): Promise<BulkDeleteChatSessionsResponse> {
  return fetchChatHistoryJson<BulkDeleteChatSessionsResponse>(
    '/api/chat/session/bulk-delete',
    {
      method: 'POST',
      body: JSON.stringify({
        session_ids: request.sessionIds,
      }),
    },
  )
}
