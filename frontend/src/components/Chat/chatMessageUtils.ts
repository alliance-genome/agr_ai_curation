import { truncateReadingFilename } from '@/components/documents/FileReadingMenu'
import { UNNAMED_FILE_LABEL } from '@/components/pdfViewer/viewerFiles'
import { isEvidenceRecord } from '@/features/curation/evidenceRecordGuard'
import type { OutputSetAsideNotice } from '@/features/curation/setAside/setAsideSummary'
import { debug } from '@/utils/env'
import type { CurationWorkspaceLaunchTarget } from '@/features/curation/navigation/openCurationWorkspace'
import type { EvidenceRecord } from '@/features/curation/types'
import type { SSEEvent } from '@/hooks/useChatStream'
import { safeGetItem, safeGetJson } from '@/lib/browserStorage'
import { normalizeOptionalText } from '@/lib/normalizeOptionalText'
import {
  pruneChatMessageCacheMessages,
  type ChatLocalStorageKeys,
} from '@/lib/chatCacheKeys'
import type { FlowStepEvidenceDetails } from '@/types/AuditEvent'

import type { CurationHandoffInfo } from './CurationHandoffCard'
import type {
  Message,
  SerializedMessage,
  StoredChatData,
  TerminalTurnState,
  RescueState,
} from './types'

export function mergeFlowChatOutputs(existing: string, nextOutput: string): string {
  const normalizedExisting = existing.trim()
  const normalizedNext = nextOutput.trim()
  if (!normalizedExisting) return normalizedNext
  if (!normalizedNext) return normalizedExisting
  return `${normalizedExisting}\n\n${normalizedNext}`
}

export function withUpdatedReviewAndCurateSessionId(
  messages: Message[],
  messageId: string,
  sessionId: string,
): Message[] {
  return messages.map((message) => {
    if (message.id !== messageId || !message.reviewAndCurateTarget) {
      return message
    }

    return {
      ...message,
      reviewAndCurateTarget: {
        ...message.reviewAndCurateTarget,
        sessionId,
      },
    }
  })
}

export function buildEvidenceReviewAndCurateTarget(
  documentId?: string | null,
  originSessionId?: string | null,
  adapterKeys?: string[] | null,
): CurationWorkspaceLaunchTarget | null {
  if (!documentId || !originSessionId) {
    return null
  }

  return {
    documentId,
    originSessionId,
    adapterKeys: adapterKeys?.map((value) => value.trim()).filter(Boolean),
  }
}

export function humanizeAdapterKey(value: string): string {
  return value
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (char) => char.toUpperCase())
}


export function extractEvidenceRecords(value: unknown): EvidenceRecord[] {
  if (!Array.isArray(value)) {
    return []
  }

  return value.filter(isEvidenceRecord)
}

export function extractFlowStepEvidenceDetails(event: SSEEvent): FlowStepEvidenceDetails | null {
  const candidates: Array<Record<string, unknown>> = []

  if (event.details && typeof event.details === 'object') {
    candidates.push(event.details as Record<string, unknown>)
  }

  candidates.push(event as Record<string, unknown>)

  for (const candidate of candidates) {
    const flowId = typeof candidate.flow_id === 'string' ? candidate.flow_id : null
    const flowName = typeof candidate.flow_name === 'string' ? candidate.flow_name : null
    const flowRunId = typeof candidate.flow_run_id === 'string' ? candidate.flow_run_id : null
    const step = typeof candidate.step === 'number' && Number.isFinite(candidate.step)
      ? candidate.step
      : null
    const evidenceCount =
      typeof candidate.evidence_count === 'number' && Number.isFinite(candidate.evidence_count)
        ? candidate.evidence_count
        : null
    const totalEvidenceRecords =
      typeof candidate.total_evidence_records === 'number'
      && Number.isFinite(candidate.total_evidence_records)
        ? candidate.total_evidence_records
        : null

    if (
      !flowId
      || !flowName
      || !flowRunId
      || step === null
      || evidenceCount === null
      || totalEvidenceRecords === null
    ) {
      continue
    }

    const evidenceRecords = extractEvidenceRecords(candidate.evidence_records)

    return {
      flow_id: flowId,
      flow_name: flowName,
      flow_run_id: flowRunId,
      step,
      tool_name: typeof candidate.tool_name === 'string' ? candidate.tool_name : null,
      agent_id: typeof candidate.agent_id === 'string' ? candidate.agent_id : null,
      agent_name: typeof candidate.agent_name === 'string' ? candidate.agent_name : null,
      evidence_records: evidenceRecords,
      evidence_count: evidenceCount,
      total_evidence_records: totalEvidenceRecords,
    }
  }

  return null
}

export function extractEventTimestamp(event: SSEEvent): Date | null {
  if (typeof event.timestamp !== 'string') {
    return null
  }

  const timestamp = new Date(event.timestamp)
  return Number.isNaN(timestamp.getTime()) ? null : timestamp
}

export function buildUserTurnMessageId(turnId: string): string {
  return `user-turn-${turnId}`
}

export function buildAssistantTurnMessageId(turnId: string): string {
  return `assistant-turn-${turnId}`
}

export function getEventTurnId(event: SSEEvent): string | null {
  return normalizeOptionalText(event.turn_id)
}

export function mergeTraceIds(existingTraceIds?: string[], traceId?: string | null): string[] | undefined {
  const normalizedTraceId = normalizeOptionalText(traceId)
  if (!normalizedTraceId) {
    return existingTraceIds && existingTraceIds.length > 0 ? existingTraceIds : undefined
  }

  if (existingTraceIds?.includes(normalizedTraceId)) {
    return existingTraceIds
  }

  const nextTraceIds = existingTraceIds ? [...existingTraceIds, normalizedTraceId] : [normalizedTraceId]
  return nextTraceIds
}

export function formatReadingChangedNoticeDisplay(
  message: Pick<Message, 'content' | 'readingNotice'>,
): { label: string; tooltip: string } {
  const notice = message.readingNotice
  if (!notice) {
    const fallbackText = message.content.startsWith('Now reading:')
      ? message.content
      : `Now reading: ${message.content}`
    return { label: fallbackText, tooltip: fallbackText }
  }

  const tooltip = notice.readingCustomized && notice.files.length > 0
    ? `Now reading: ${notice.files
        .map((file) => {
          const name = file.displayName || UNNAMED_FILE_LABEL
          return file.role === 'main' ? `${name} (main paper)` : name
        })
        .join(', ')}`
    : message.content

  if (!notice.readingCustomized) {
    return { label: 'Now reading: All ready files', tooltip }
  }

  if (notice.files.length === 0) {
    return { label: 'Now reading: Nothing selected', tooltip }
  }

  if (notice.files.length === 1) {
    const onlyFile = notice.files[0]!
    if (onlyFile.role === 'main') {
      return { label: 'Now reading: Main paper', tooltip }
    }
    const displayName = onlyFile.displayName || UNNAMED_FILE_LABEL
    return { label: `Now reading: ${truncateReadingFilename(displayName)}`, tooltip }
  }

  return {
    label: `Now reading: ${notice.files.length} files`,
    tooltip,
  }
}

export function findAssistantMessageIndex(messages: Message[], turnId: string): number {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index]
    if (
      message.role === 'assistant'
      && message.type !== 'reading_changed'
      && message.type !== 'file_download'
      && message.turnId === turnId
    ) {
      return index
    }
  }

  return -1
}

export function withTraceIdOnAssistantTurn(
  messages: Message[],
  traceId?: string | null,
  turnId?: string | null,
): Message[] {
  const normalizedTraceId = normalizeOptionalText(traceId)
  if (!normalizedTraceId) {
    return messages
  }

  const nextMessages = [...messages]
  let targetIndex = -1
  if (turnId) {
    targetIndex = findAssistantMessageIndex(nextMessages, turnId)
  } else {
    for (let index = nextMessages.length - 1; index >= 0; index -= 1) {
      if (nextMessages[index].role === 'assistant' && nextMessages[index].type !== 'reading_changed') {
        targetIndex = index
        break
      }
    }
  }

  if (targetIndex === -1) {
    return messages
  }

  const targetMessage = nextMessages[targetIndex]
  const nextTraceIds = mergeTraceIds(targetMessage.traceIds, normalizedTraceId)
  if (nextTraceIds === targetMessage.traceIds) {
    return messages
  }

  nextMessages[targetIndex] = {
    ...targetMessage,
    traceIds: nextTraceIds,
  }
  return nextMessages
}

export function upsertAssistantTurnMessage(
  messages: Message[],
  options: {
    turnId: string
    content?: string
    timestamp?: Date
    traceId?: string | null
    terminalState?: TerminalTurnState | null
    terminalMessage?: string | null
    rescueState?: RescueState
  },
): Message[] {
  const existingIndex = findAssistantMessageIndex(messages, options.turnId)
  const existingMessage = existingIndex >= 0 ? messages[existingIndex] : null
  const terminalMessage = options.terminalMessage ?? existingMessage?.terminalMessage ?? null
  const nextContent = options.content ?? existingMessage?.content ?? terminalMessage ?? ''

  const nextMessage: Message = {
    ...(existingMessage ?? {}),
    role: 'assistant',
    id: existingMessage?.id ?? buildAssistantTurnMessageId(options.turnId),
    turnId: options.turnId,
    content: nextContent,
    timestamp: existingMessage?.timestamp ?? options.timestamp ?? new Date(),
    traceIds: mergeTraceIds(existingMessage?.traceIds, options.traceId),
    terminalState: options.terminalState ?? existingMessage?.terminalState ?? null,
    terminalMessage,
    rescueState: options.rescueState ?? existingMessage?.rescueState ?? null,
  }

  if (existingIndex === -1) {
    return [...messages, nextMessage]
  }

  const nextMessages = [...messages]
  nextMessages[existingIndex] = nextMessage
  return nextMessages
}

/** Adds a chat table's set-aside notice to the assistant message of its turn, once per output. */
export function addAssistantSetAsideNotice(
  messages: Message[],
  turnId: string,
  notice: OutputSetAsideNotice,
): Message[] {
  const index = findAssistantMessageIndex(messages, turnId)
  if (index === -1) return messages
  const existing = messages[index].setAsideNotices ?? []
  if (existing.some((item) => item.outputKey === notice.outputKey)) return messages
  const next = [...messages]
  next[index] = { ...messages[index], setAsideNotices: [...existing, notice] }
  return next
}

export function isLegacyEmptyFlowSummaryPlaceholder(content: string): boolean {
  return content.trim() === 'No final user-visible output was emitted.'
}

function sameSessionIds(left?: string[], right?: string[]): boolean {
  if (!left || !right || left.length !== right.length) {
    return false
  }
  return left.every((sessionId, index) => sessionId === right[index])
}

export function withCurationHandoff(
  messages: Message[],
  handoff: CurationHandoffInfo,
  options: {
    turnId?: string | null
    timestamp: Date
    traceId?: string | null
  },
): Message[] {
  if (handoff.reviewSessionIds.length === 0) {
    return messages
  }

  if (options.turnId) {
    const existingIndex = findAssistantMessageIndex(messages, options.turnId)
    if (existingIndex >= 0) {
      const existing = messages[existingIndex]
      const nextMessages = [...messages]
      nextMessages[existingIndex] = {
        ...existing,
        traceIds: mergeTraceIds(existing.traceIds, options.traceId),
        curationHandoff: handoff,
      }
      return nextMessages
    }

    return [
      ...messages,
      {
        role: 'assistant',
        id: buildAssistantTurnMessageId(options.turnId),
        turnId: options.turnId,
        content: '',
        timestamp: options.timestamp,
        traceIds: mergeTraceIds([], options.traceId),
        curationHandoff: handoff,
      },
    ]
  }

  const lastIndex = messages.length - 1
  const lastMessage = lastIndex >= 0 ? messages[lastIndex] : null
  if (
    lastMessage
    && lastMessage.role === 'assistant'
    && lastMessage.type !== 'reading_changed'
    && lastMessage.type !== 'file_download'
  ) {
    if (sameSessionIds(lastMessage.curationHandoff?.reviewSessionIds, handoff.reviewSessionIds)) {
      return messages
    }
    if (!lastMessage.curationHandoff) {
      const nextMessages = [...messages]
      nextMessages[lastIndex] = {
        ...lastMessage,
        traceIds: mergeTraceIds(lastMessage.traceIds, options.traceId),
        curationHandoff: handoff,
      }
      return nextMessages
    }
  }

  return [
    ...messages,
    {
      role: 'assistant',
      id: `curation-handoff-${handoff.reviewSessionIds.join('-')}`,
      content: '',
      timestamp: options.timestamp,
      traceIds: mergeTraceIds([], options.traceId),
      curationHandoff: handoff,
    },
  ]
}

export function getAssistantStatusNotice(message: Message): {
  tone: 'info' | 'warning' | 'error'
  text: string
} | null {
  switch (message.terminalState) {
    case 'turn_interrupted':
      return {
        tone: 'warning',
        text: message.terminalMessage ?? 'The response was interrupted before it could be saved.',
      }
    case 'turn_failed':
      return {
        tone: 'error',
        text: message.terminalMessage ?? 'The request did not finish. Any visible response may be incomplete.',
      }
    case 'turn_save_failed':
      if (message.rescueState === 'pending') {
        return {
          tone: 'info',
          text: 'Saving this response to chat history...',
        }
      }

      if (message.rescueState === 'failed') {
        return {
          tone: 'error',
          text: message.terminalMessage ?? 'This response could not be saved to chat history.',
        }
      }

      return null
    case 'session_gone':
      return {
        tone: 'error',
        text: message.terminalMessage ?? 'This chat session is no longer available.',
      }
    default:
      return null
  }
}

export function getTerminalTurnDefaultMessage(
  state: Exclude<TerminalTurnState, 'turn_completed'>,
): string {
  switch (state) {
    case 'turn_interrupted':
      return 'The response was interrupted before it could be saved.'
    case 'turn_failed':
      return 'The request did not finish. Any visible response may be incomplete.'
    case 'turn_save_failed':
      return 'The response completed, but it could not be saved to chat history.'
    case 'session_gone':
      return 'This chat session is no longer available.'
    default:
      return 'The response could not be completed.'
  }
}

export function withFlowStepEvidenceMessage(
  messages: Message[],
  flowStepEvidence: FlowStepEvidenceDetails,
  timestamp: Date,
): Message[] {
  const existingIndex = messages.findIndex((message) =>
    message.role === 'flow'
    && message.flowStepEvidence?.flow_run_id === flowStepEvidence.flow_run_id
    && message.flowStepEvidence?.step === flowStepEvidence.step
    && message.flowStepEvidence?.tool_name === flowStepEvidence.tool_name
  )

  const nextMessage: Message = {
    role: 'flow',
    content: '',
    timestamp,
    id: `flow-evidence-${flowStepEvidence.flow_run_id}-${flowStepEvidence.step}-${flowStepEvidence.tool_name ?? flowStepEvidence.agent_id ?? 'step'}`,
    flowStepEvidence,
    evidenceRecords: flowStepEvidence.evidence_records,
  }

  if (existingIndex === -1) {
    return [...messages, nextMessage]
  }

  const nextMessages = [...messages]
  nextMessages[existingIndex] = {
    ...nextMessages[existingIndex],
    ...nextMessage,
  }
  return nextMessages
}

const DUPLICATE_EVIDENCE_LABEL_RE = /^(?:[-*]\s+)?\*{0,2}(evidence|citations|sources)\*{0,2}:/i

export function stripDuplicateEvidenceSections(content: string): string {
  if (!content) {
    return content
  }

  const lines = content.split('\n')
  const keptLines: string[] = []
  let skippingBlock = false
  let skipIndent = 0

  for (const line of lines) {
    const trimmed = line.trim()
    const indent = line.length - line.trimStart().length

    if (DUPLICATE_EVIDENCE_LABEL_RE.test(trimmed)) {
      skippingBlock = true
      skipIndent = indent
      continue
    }

    if (skippingBlock) {
      if (!trimmed) {
        continue
      }

      const isContinuation = indent > skipIndent || /^[>*-]/.test(trimmed)
      if (isContinuation) {
        continue
      }

      skippingBlock = false
    }

    keptLines.push(line)
  }

  return keptLines
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

export function sanitizeStoredMessage(message: SerializedMessage): Message {
  message = { ...message, validationReviewSnapshot: Boolean(message.validationReview) }
  const hasEvidenceRecords = (message.evidenceRecords?.length ?? 0) > 0
  const hasExplicitEvidenceCurationMetadata =
    typeof message.evidenceCurationSupported === 'boolean'
    || Boolean(message.evidenceCurationAdapterKey)
  const hasAdapterScopedReviewTarget =
    Array.isArray(message.reviewAndCurateTarget?.adapterKeys)
    && message.reviewAndCurateTarget.adapterKeys.length > 0
  const messageContent = normalizeOptionalText(message.content)
  const terminalMessage = normalizeOptionalText(message.terminalMessage)
  if (!messageContent && !terminalMessage && !(message.curationHandoff?.reviewSessionIds.length)) {
    console.error('[Chat] Restored message was missing display content:', message)
    return {
      ...message,
      content: '[Message content unavailable]',
      terminalMessage: null,
      timestamp: new Date(message.timestamp),
    }
  }

  return {
    ...message,
    content: hasEvidenceRecords
      ? stripDuplicateEvidenceSections(messageContent || terminalMessage || '')
      : (messageContent || terminalMessage || ''),
    reviewAndCurateTarget:
      hasEvidenceRecords
      && !hasExplicitEvidenceCurationMetadata
      && !hasAdapterScopedReviewTarget
        ? null
        : message.reviewAndCurateTarget,
    timestamp: new Date(message.timestamp),
  }
}

function isStoredChatData(value: unknown): value is StoredChatData {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return false
  }

  const data = value as Partial<StoredChatData>
  return (
    'session_id' in data
    && (typeof data.session_id === 'string' || data.session_id === null)
    && Array.isArray(data.messages)
  )
}

function withEvidenceReviewAndCurateTarget(
  message: Message,
  reviewAndCurateTarget?: CurationWorkspaceLaunchTarget | null,
): Message {
  if (!reviewAndCurateTarget) {
    return message
  }

  if (message.reviewAndCurateTarget?.sessionId) {
    return message
  }

  return {
    ...message,
    reviewAndCurateTarget,
  }
}

export function withEvidenceRecords(
  messages: Message[],
  evidenceRecords: EvidenceRecord[],
  options?: {
    turnId?: string | null
    reviewAndCurateTarget?: CurationWorkspaceLaunchTarget | null
    evidenceCurationSupported?: boolean | null
    evidenceCurationAdapterKey?: string | null
  },
): Message[] {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index]
    if (
      message.role !== 'assistant'
      || message.type === 'reading_changed'
      || (options?.turnId && message.turnId !== options.turnId)
    ) {
      continue
    }

    const nextMessages = [...messages]
    nextMessages[index] = withEvidenceReviewAndCurateTarget({
      ...message,
      content: evidenceRecords.length > 0
        ? stripDuplicateEvidenceSections(message.content)
        : message.content,
      evidenceRecords,
      evidenceCurationSupported: options?.evidenceCurationSupported ?? message.evidenceCurationSupported ?? null,
      evidenceCurationAdapterKey: options?.evidenceCurationAdapterKey ?? message.evidenceCurationAdapterKey ?? null,
    }, options?.reviewAndCurateTarget)
    return nextMessages
  }

  return messages
}

export function withMissingEvidenceReviewAndCurateTargets(
  messages: Message[],
  documentId?: string | null,
  originSessionId?: string | null,
): Message[] {
  if (!documentId || !originSessionId) {
    return messages
  }

  let didChange = false
  const nextMessages = messages.map((message) => {
    if (
      message.role !== 'assistant'
      || message.reviewAndCurateTarget
      || message.evidenceCurationSupported !== true
      || !message.evidenceCurationAdapterKey
    ) {
      return message
    }

    const reviewAndCurateTarget = buildEvidenceReviewAndCurateTarget(
      documentId,
      originSessionId,
      [message.evidenceCurationAdapterKey],
    )
    if (!reviewAndCurateTarget) {
      return message
    }

    didChange = true
    return {
      ...message,
      reviewAndCurateTarget,
    }
  })

  return didChange ? nextMessages : messages
}

export function shouldShowCurationDbWarning(status?: string | null): boolean {
  return status !== 'connected' && status !== 'not_configured'
}

export function loadMessagesFromStorage(
  storageKeys: ChatLocalStorageKeys | null,
  sessionId?: string | null,
): Message[] {
  if (!storageKeys) {
    return []
  }

  const parsed = safeGetJson<unknown>(() => window.localStorage, storageKeys.messages, {
    owner: 'chat',
    key: storageKeys.messages,
    workflowCritical: true,
  })
  const storedSessionId = safeGetItem(() => window.localStorage, storageKeys.sessionId, {
    owner: 'chat',
    key: storageKeys.sessionId,
    workflowCritical: true,
  })
  const currentSessionId = sessionId ?? (storedSessionId.ok ? storedSessionId.value : null)
  const data = parsed.ok ? parsed.value : null
  const storedData = isStoredChatData(data) ? data : null

  debug.log('[Chat] loadMessagesFromStorage called:', {
    hasStoredMessages: parsed.ok && !!parsed.value,
    storedLength: storedData?.messages.length ?? 0,
    currentSessionId: currentSessionId || 'none',
  })

  if (!parsed.ok) {
    return []
  }

  if (storedData) {
    debug.log('[Chat] Found session-scoped stored messages:', {
      storedSessionId: storedData.session_id,
      currentSessionId,
      match: storedData.session_id === currentSessionId,
      messageCount: storedData.messages.length,
    })
    if (storedData.session_id === currentSessionId) {
      debug.log('[Chat] Session match - restoring messages')
      return pruneChatMessageCacheMessages(storedData.messages).map(sanitizeStoredMessage)
    }

    debug.log('[Chat] Session mismatch - skipping restore for current session')
    return []
  }

  if (data) {
    debug.log('[Chat] Stored messages are missing session scope - skipping restore')
  }
  debug.log('[Chat] No messages to restore')
  return []
}
