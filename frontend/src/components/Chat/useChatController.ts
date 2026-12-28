import { useState, useRef, useEffect, useCallback, useMemo } from 'react'
import type React from 'react'
import { useNavigate } from 'react-router-dom'

import { debug } from '@/utils/env'
import { HOME_PDF_VIEWER_OWNER } from '@/components/pdfViewer/pdfEvents'
import { copyText } from '@/components/Chat/copyText'
import {
  fetchCurationPrepPreview,
  runCurationPrep,
  type CurationPrepPreview,
} from '@/features/curation/services/curationPrepService'
import { readCurationApiError } from '@/features/curation/services/api'
import {
  openCurationWorkspace,
  type CurationWorkspaceLaunchTarget,
} from '@/features/curation/navigation/openCurationWorkspace'
import { rehydrateChatDocumentFromSource } from '@/features/documents/chatDocumentRehydration'
import {
  completeDocumentLoad,
  failDocumentLoad,
} from '@/features/documents/documentLoadEvents'
import {
  beginChatDocumentIntent,
  invalidateChatDocumentIntent,
} from '@/features/documents/chatDocumentIntent'
import { submitFeedback } from '@/services/feedbackService'
import {
  clearChatRoutePreference,
  fetchChatRoutePreference,
  getChatRoutePreferenceAuthGeneration,
  getChatRoutePreferenceVersion,
  subscribeChatRoutePreference,
  type ChatRoutePreference,
} from '@/services/chatRoutePreferenceService'
import { useAuth } from '@/contexts/AuthContext'
import {
  CHAT_RUN_TERMINAL_EVENT,
  type ChatRunTerminalEventDetail,
  type SSEEvent,
} from '@/hooks/useChatStream'
import { emitGlobalToast } from '@/lib/globalNotifications'
import type { LatestIntentOperation } from '@/lib/latestIntent'
import {
  safeRemoveItem,
  safeSetJson,
} from '@/lib/browserStorage'
import { normalizeOptionalText } from '@/lib/normalizeOptionalText'
import { getStreamEventSessionId } from '@/lib/streamEventSession'
import { buildTurnId } from '@/lib/turnId'
import {
  clearChatRenderCacheForSession,
  getChatLocalStorageKeys,
  pruneChatMessageCacheMessages,
} from '@/lib/chatCacheKeys'
import {
  formatReadingLabel,
  formatReadingTooltip,
  type ChatReadingSummary,
  type ReadingSaveWaitResult,
  type SessionReadingPreference,
} from '@/components/documents/FileReadingMenu'
import type { ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { usePaperFiles } from '@/features/documents/usePaperFiles'
import {
  buildRestorableChatMessages,
  extractEvidenceCurationSupport,
  updateChatSessionReadingFiles,
} from '@/services/chatHistoryApi'
import type { ChatHeaderReadingControl } from './ChatHeader'

import {
  MIXED_CURATION_PREP_WARNING_MESSAGE,
  UNSUPPORTED_CURATION_REVIEW_MESSAGE,
} from './constants'
import {
  getFriendlyProgressMessage,
  isNonRenderedMetadataEvent,
  shouldShowInChat,
} from './chatProgress'
import { deriveFlowRunProgress } from './flowRunProgress'
import {
  buildEvidenceReviewAndCurateTarget,
  buildUserTurnMessageId,
  extractEventTimestamp,
  extractEvidenceRecords,
  extractFlowStepEvidenceDetails,
  findAssistantMessageIndex,
  getEventTurnId,
  getTerminalTurnDefaultMessage,
  humanizeAdapterKey,
  loadMessagesFromStorage,
  mergeTraceIds,
  mergeFlowChatOutputs,
  sanitizeStoredMessage,
  shouldShowCurationDbWarning,
  upsertAssistantTurnMessage,
  addAssistantSetAsideNotice,
  withCurationHandoff,
  withEvidenceRecords,
  withFlowStepEvidenceMessage,
  withMissingEvidenceReviewAndCurateTargets,
  withTraceIdOnAssistantTurn,
  withUpdatedReviewAndCurateSessionId,
} from './chatMessageUtils'
import type {
  ActiveDocument,
  ChatProps,
  ConversationStatus,
  Message,
  PrepStatus,
  RestoredChatTranscript,
  SerializedMessage,
  StoredChatData,
} from './types'
import { extractCurationHandoffFromEvent } from './CurationHandoffCard'
import type { FileInfo } from './FileDownloadCard'
import { readChatSetAsideNotice, readOutputSetAside } from '@/features/curation/setAside/setAsideSummary'

type ChatStreamEvent = SSEEvent & {
  session_id?: unknown
}

function toRestoredMessages(transcript: RestoredChatTranscript): Message[] {
  return transcript.messages.map(sanitizeStoredMessage)
}

function computeIsReadingSelectionEmpty(params: {
  activeDocumentId: string | null
  readingPreference: SessionReadingPreference
  readyFiles: readonly ViewerFile[]
  isLoadingFiles: boolean
  isFilesError: boolean
}): boolean {
  const { activeDocumentId, readingPreference, readyFiles, isLoadingFiles, isFilesError } = params
  if (!activeDocumentId) {
    return false
  }
  const isCustomizedForDoc = Boolean(
    readingPreference.customized && readingPreference.documentId === activeDocumentId,
  )
  // An explicit empty customized selection is already known empty while files load or fail.
  if (isCustomizedForDoc && (readingPreference.fileIds?.length ?? 0) === 0) {
    return true
  }
  if (isLoadingFiles || isFilesError) {
    return false
  }
  if (readyFiles.length === 0) {
    return true
  }
  if (!isCustomizedForDoc) {
    return false
  }
  const allowed = new Set(readingPreference.fileIds ?? [])
  return !readyFiles.some((file) => allowed.has(file.file_id))
}

export function useChatController({
  sessionId: propSessionId,
  onSessionChange,
  onDocumentContextChange,
  restoredTranscript = null,
  restoredSessionReading = null,
  onReadingSummaryChange,
  canStartChatTurn,
  events,
  eventStreamVersion,
  processedEventCount,
  isLoading,
  sendMessage,
  markEventsProcessed,
}: ChatProps) {
  const navigate = useNavigate()
  const { user } = useAuth()
  const feedbackSessionId = typeof propSessionId === 'string' && propSessionId.trim().length > 0
    ? propSessionId.trim()
    : null
  const storageUserId = user?.uid ?? null
  const chatStorageKeys = useMemo(
    () => (storageUserId ? getChatLocalStorageKeys(storageUserId) : null),
    [storageUserId],
  )
  // A resumed session renders the durable transcript handed down by HomePage;
  // otherwise the browser cache restores the current session.
  const initialRestoredTranscript = restoredTranscript?.sessionId === propSessionId
    ? restoredTranscript
    : null
  const [messages, setMessages] = useState<Message[]>(() => (
    initialRestoredTranscript
      ? toRestoredMessages(initialRestoredTranscript)
      : loadMessagesFromStorage(chatStorageKeys, propSessionId)
  ))
  const [inputMessage, setInputMessage] = useState('')
  const [chatRouteStateUserId, setChatRouteStateUserId] = useState<string | null>(storageUserId)
  const [chatRoutePreference, setChatRoutePreference] = useState<ChatRoutePreference | null>(null)
  const [chatRouteLoadError, setChatRouteLoadError] = useState<string | null>(null)
  const [isResettingChatRoute, setIsResettingChatRoute] = useState(false)
  const [liveExplicitFlowSessionId, setLiveExplicitFlowSessionId] = useState<string | null>(null)
  const resettingChatRouteRef = useRef(false)
  const chatRouteLoadRequestSeqRef = useRef(0)
  const chatRouteResetRequestSeqRef = useRef(0)
  const [progressMessage, setProgressMessage] = useState<string>('')
  const flowProgress = useMemo(
    () => deriveFlowRunProgress(events, propSessionId),
    [events, propSessionId],
  )
  const [activeDocument, setActiveDocumentState] = useState<ActiveDocument | null>(null)
  const initialReadingPreference: SessionReadingPreference = (
    restoredSessionReading && restoredSessionReading.sessionId === propSessionId
  )
    ? restoredSessionReading
    : {
        sessionId: propSessionId,
        boundDocumentId: null,
        customized: false,
        documentId: null,
        fileIds: null,
      }
  const [readingPreference, setReadingPreference] = useState<SessionReadingPreference>(
    initialReadingPreference,
  )
  const [readingSaveError, setReadingSaveError] = useState<string | null>(null)
  const [weaviateConnected, setWeaviateConnected] = useState(true)
  const [showCurationDbWarning, setShowCurationDbWarning] = useState(false)
  const [conversationStatus, setConversationStatus] = useState<ConversationStatus | null>(null)
  const [isResetting, setIsResetting] = useState(false)
  const [isUnloadingPDF, setIsUnloadingPDF] = useState(false)
  const [feedbackDialogOpen, setFeedbackDialogOpen] = useState(false)
  const [feedbackMessageData, setFeedbackMessageData] = useState<{
    content: string
    traceIds: string[]
  } | null>(null)
  const [prepDialogOpen, setPrepDialogOpen] = useState(false)
  const [prepPreview, setPrepPreview] = useState<CurationPrepPreview | null>(null)
  const prepPreviewBaselineRef = useRef<{
    documentId: string | null
    networkFetchSeq: number
  } | null>(null)
  const paperFilesNetworkFetchSeqRef = useRef<number>(0)
  const [isLoadingPrepPreview, setIsLoadingPrepPreview] = useState(false)
  const [isPreparingCuration, setIsPreparingCuration] = useState(false)
  const [prepDialogError, setPrepDialogError] = useState<string | null>(null)
  const [prepStatus, setPrepStatus] = useState<PrepStatus | null>(null)
  const [refinePrompt, setRefinePrompt] = useState<string | null>(null)
  const [refineText, setRefineText] = useState<string>('')
  const [limitNotices, setLimitNotices] = useState<string[]>([])
  const messagesContainerRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const sessionIdCopyTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const assistantBuffersRef = useRef<Record<string, string>>({})
  const flowChatOutputsRef = useRef<Record<string, {
    content: string
    identities: Set<string>
  }>>({})
  const activeTurnIdRef = useRef<string | null>(null)
  const rescuedTurnIdsRef = useRef<Set<string>>(new Set())
  const latestMessagesRef = useRef<Message[]>(messages)
  const latestSessionIdRef = useRef<string | null>(propSessionId)
  const sessionStateVersionRef = useRef(0)
  const persistTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const restoredSessionRef = useRef<string | null>(initialRestoredTranscript ? propSessionId : null)
  const consumedRestoredTranscriptRef = useRef<RestoredChatTranscript | null>(initialRestoredTranscript)
  const consumedRestoredSessionReadingRef = useRef<SessionReadingPreference | null>(
    restoredSessionReading && restoredSessionReading.sessionId === propSessionId
      ? restoredSessionReading
      : null,
  )
  const mountedRef = useRef(true)
  const activeDocumentIdRef = useRef<string | null>(null)
  const readingPreferenceRef = useRef<SessionReadingPreference>(initialReadingPreference)
  const lastConfirmedReadingRef = useRef<SessionReadingPreference>(initialReadingPreference)
  const readingUpdateSeqRef = useRef(0)
  const readingSaveTailRef = useRef<Promise<void>>(Promise.resolve())
  const pendingReadingSavesRef = useRef<Set<number>>(new Set())
  const lastSettledReadingSaveRef = useRef<{ seq: number; ok: boolean; error: string | null }>({
    seq: 0,
    ok: true,
    error: null,
  })
  const pendingSubmissionRef = useRef(false)
  const isLoadingRef = useRef(isLoading)
  const documentMutationEpochRef = useRef(0)
  const documentUnloadInFlightRef = useRef(false)
  const readyFilesRef = useRef<ViewerFile[]>([])
  const paperFilesStateRef = useRef<{ isLoading: boolean; isError: boolean; errorMessage: string | null }>({
    isLoading: false,
    isError: false,
    errorMessage: null,
  })
  const messageStorageUserIdRef = useRef<string | null>(storageUserId)
  const storageUserIdRef = useRef<string | null>(storageUserId)
  const previousSessionIdRef = useRef<string | null>(propSessionId)
  const documentOperationRef = useRef<LatestIntentOperation | null>(null)

  const beginDocumentOperation = useCallback(() => {
    documentMutationEpochRef.current += 1
    const operation = beginChatDocumentIntent()
    documentOperationRef.current = operation
    onDocumentContextChange?.(null)
    return operation
  }, [onDocumentContextChange])

  const publishDocumentContext = useCallback((
    document: ActiveDocument | null,
    operation: LatestIntentOperation,
    sessionId: string | null = latestSessionIdRef.current,
  ) => {
    if (!operation.ownsLatest()) return
    onDocumentContextChange?.({
      userId: storageUserId,
      sessionId,
      documentId: document?.id,
      operation,
    })
  }, [onDocumentContextChange, storageUserId])
  const setActiveDocument = useCallback((nextDocument: ActiveDocument | null) => {
    activeDocumentIdRef.current = nextDocument?.id ?? null
    setActiveDocumentState(nextDocument)
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const normalizedSessionId = normalizeOptionalText(propSessionId)
  const [sessionIdCopied, setSessionIdCopied] = useState(false)
  const paperFiles = usePaperFiles(activeDocument?.id ?? null)
  paperFilesNetworkFetchSeqRef.current = paperFiles.networkFetchSeq

  const activeDocumentId = activeDocument?.id ?? null
  const paperFilesErrorMessage = paperFiles.isError
    ? (paperFiles.error?.message || 'Unable to load paper files.')
    : null
  isLoadingRef.current = isLoading
  activeDocumentIdRef.current = activeDocumentId
  readingPreferenceRef.current = readingPreference
  readyFilesRef.current = paperFiles.readyFiles
  paperFilesStateRef.current = {
    isLoading: paperFiles.isLoading,
    isError: paperFiles.isError,
    errorMessage: paperFilesErrorMessage,
  }

  const hasDocumentSessionMismatch = Boolean(
    activeDocumentId
    && readingPreference.boundDocumentId
    && readingPreference.boundDocumentId !== activeDocumentId,
  )
  const isReadingCustomizedForDocument = Boolean(
    activeDocumentId
    && readingPreference.customized
    && readingPreference.documentId === activeDocumentId,
  )
  const selectedReadingFileIds = useMemo(() => {
    if (!activeDocumentId) {
      return []
    }
    if (!isReadingCustomizedForDocument) {
      return paperFiles.readyFiles.map((file) => file.file_id)
    }
    const allowed = new Set(readingPreference.fileIds ?? [])
    return paperFiles.readyFiles
      .filter((file) => allowed.has(file.file_id))
      .map((file) => file.file_id)
  }, [
    activeDocumentId,
    isReadingCustomizedForDocument,
    paperFiles.readyFiles,
    readingPreference.fileIds,
  ])

  const isReadingSelectionEmpty = computeIsReadingSelectionEmpty({
    activeDocumentId,
    readingPreference,
    readyFiles: paperFiles.readyFiles,
    isLoadingFiles: paperFiles.isLoading,
    isFilesError: paperFiles.isError,
  })
  const readingFilesError = activeDocumentId && !isReadingSelectionEmpty
    ? paperFilesErrorMessage
    : null
  const isReadingSendBlocked = isReadingSelectionEmpty || Boolean(readingFilesError)

  const waitForReadingSave = useCallback(async (
    expectedSessionId: string | null,
    expectedDocumentId: string | null,
  ): Promise<ReadingSaveWaitResult> => {
    let waitedForSeq: number | null = null
    while (pendingReadingSavesRef.current.size > 0) {
      const tailPromise = readingSaveTailRef.current
      waitedForSeq = readingUpdateSeqRef.current
      await tailPromise
      if (!mountedRef.current) {
        return { ok: false, error: 'Chat view unmounted before Reading update finished.' }
      }
      if (documentUnloadInFlightRef.current) {
        return { ok: false, error: 'Document is being unloaded.' }
      }
      if (
        latestSessionIdRef.current !== expectedSessionId
        || activeDocumentIdRef.current !== expectedDocumentId
      ) {
        return { ok: false, error: 'Active paper or session changed while saving Reading selection.' }
      }
    }

    if (documentUnloadInFlightRef.current) {
      return { ok: false, error: 'Document is being unloaded.' }
    }

    if (
      waitedForSeq !== null
      && lastSettledReadingSaveRef.current.seq >= waitedForSeq
      && !lastSettledReadingSaveRef.current.ok
    ) {
      return {
        ok: false,
        error: lastSettledReadingSaveRef.current.error ?? 'Failed to save Reading file selection.',
      }
    }

    const latestEmpty = computeIsReadingSelectionEmpty({
      activeDocumentId: activeDocumentIdRef.current,
      readingPreference: readingPreferenceRef.current,
      readyFiles: readyFilesRef.current,
      isLoadingFiles: paperFilesStateRef.current.isLoading,
      isFilesError: paperFilesStateRef.current.isError,
    })
    if (latestEmpty) {
      return {
        ok: false,
        error: 'Select at least one file in Reading to continue.',
      }
    }

    if (activeDocumentIdRef.current && paperFilesStateRef.current.isError) {
      return {
        ok: false,
        error: paperFilesStateRef.current.errorMessage ?? 'Unable to load paper files.',
      }
    }

    return { ok: true }
  }, [])

  const readingSummary = useMemo<ChatReadingSummary | null>(() => {
    if (!activeDocumentId) {
      return null
    }
    return {
      documentId: activeDocumentId,
      readyFiles: paperFiles.readyFiles,
      pendingSupplements: paperFiles.pendingSupplements,
      selectedFileIds: selectedReadingFileIds,
      customized: isReadingCustomizedForDocument,
      label: formatReadingLabel(paperFiles.readyFiles, selectedReadingFileIds),
      tooltip: formatReadingTooltip(
        paperFiles.readyFiles,
        selectedReadingFileIds,
        undefined,
        paperFiles.pendingSupplements,
      ),
      isEmptySelection: isReadingSelectionEmpty,
      isLoadingFiles: paperFiles.isLoading,
      filesError: paperFilesErrorMessage,
      waitForPendingSave: waitForReadingSave,
    }
  }, [
    activeDocumentId,
    isReadingCustomizedForDocument,
    isReadingSelectionEmpty,
    paperFiles.isLoading,
    paperFiles.pendingSupplements,
    paperFiles.readyFiles,
    paperFilesErrorMessage,
    selectedReadingFileIds,
    waitForReadingSave,
  ])

  useEffect(() => {
    onReadingSummaryChange?.(readingSummary)
  }, [onReadingSummaryChange, readingSummary])

  // Track ALL trace IDs from this session for feedback
  const sessionTraceIds = useRef<string[]>([])

  // Keep "latest" refs synchronized during render to avoid stale values during unmount cleanup.
  latestMessagesRef.current = messages
  if (messageStorageUserIdRef.current === storageUserId) {
    latestSessionIdRef.current = propSessionId
  }

  const persistMessagesToStorage = useCallback((nextMessages: Message[], sessionId: string | null) => {
    try {
      if (!sessionId || !chatStorageKeys || messageStorageUserIdRef.current !== storageUserId) return

      if (nextMessages.length === 0) {
        safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
          owner: 'chat',
          workflowCritical: true,
        })
        return
      }

      const serialized: SerializedMessage[] = nextMessages.map(msg => ({
        ...msg,
        timestamp: msg.timestamp.toISOString()
      }))
      const prunedMessages = pruneChatMessageCacheMessages(serialized)
      if (prunedMessages.length === 0) {
        safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
          owner: 'chat',
          workflowCritical: true,
        })
        return
      }

      const storageData: StoredChatData = {
        session_id: sessionId,
        messages: prunedMessages
      }
      safeSetJson(() => window.localStorage, chatStorageKeys.messages, storageData, {
        owner: 'chat',
        workflowCritical: true,
      })
    } catch (error) {
      console.warn('Failed to persist messages to localStorage:', error)
    }
  }, [chatStorageKeys, storageUserId])

  const clearStoredActiveDocument = useCallback(() => {
    if (!chatStorageKeys) {
      return
    }
    safeRemoveItem(() => window.localStorage, chatStorageKeys.activeDocument, {
      owner: 'chat',
      workflowCritical: true,
    })
  }, [chatStorageKeys])

  const clearStoredMessages = useCallback(() => {
    if (!chatStorageKeys) {
      return
    }
    safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
      owner: 'chat',
      workflowCritical: true,
    })
  }, [chatStorageKeys])

  const restoreDocumentToPdfViewer = useCallback(async (
    document: ActiveDocument,
    operation: LatestIntentOperation,
  ) => {
    await rehydrateChatDocumentFromSource({
      loadDocument: async () => document,
      chatStorageKeys,
      ownerToken: HOME_PDF_VIEWER_OWNER,
      operation,
    })
  }, [chatStorageKeys])

  const clearProgressState = useCallback(() => {
    setProgressMessage('')
  }, [])

  const invalidateTurnRuntimeState = useCallback(() => {
    sessionStateVersionRef.current += 1
    assistantBuffersRef.current = {}
    flowChatOutputsRef.current = {}
    activeTurnIdRef.current = null
    rescuedTurnIdsRef.current = new Set()
  }, [])

  const getAssistantTurnContent = useCallback((turnId: string): string => {
    const bufferedContent = assistantBuffersRef.current[turnId]
    if (bufferedContent) {
      return bufferedContent
    }

    const assistantIndex = findAssistantMessageIndex(latestMessagesRef.current, turnId)
    return assistantIndex >= 0 ? latestMessagesRef.current[assistantIndex].content : ''
  }, [])

  const handleAssistantRescue = useCallback(async (
    sessionId: string,
    turnId: string,
    traceId?: string | null,
  ) => {
    const rescueSessionVersion = sessionStateVersionRef.current

    if (rescuedTurnIdsRef.current.has(turnId)) {
      return
    }

    rescuedTurnIdsRef.current.add(turnId)
    const assistantContent = getAssistantTurnContent(turnId)

    if (!assistantContent.trim()) {
      if (sessionStateVersionRef.current !== rescueSessionVersion) {
        return
      }
      setMessages((prev) => upsertAssistantTurnMessage(prev, {
        turnId,
        traceId,
        terminalState: 'turn_save_failed',
        terminalMessage: 'The response completed, but it could not be saved to chat history.',
        rescueState: 'failed',
      }))
      return
    }

    try {
      const response = await fetch(`/api/chat/${encodeURIComponent(sessionId)}/assistant-rescue`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          turn_id: turnId,
          content: assistantContent,
          trace_id: traceId ?? undefined,
        }),
      })

      if (!response.ok) {
        throw new Error(await readCurationApiError(response))
      }

      const payload = await response.json() as {
        trace_id?: string | null
      }

      if (sessionStateVersionRef.current !== rescueSessionVersion) {
        return
      }

      setMessages((prev) => upsertAssistantTurnMessage(prev, {
        turnId,
        content: assistantContent,
        traceId: payload.trace_id ?? traceId,
        terminalState: 'turn_completed',
        terminalMessage: null,
        rescueState: null,
      }))
    } catch (error) {
      const errorMessage = error instanceof Error
        ? error.message
        : 'Failed to rescue the assistant response.'
      if (sessionStateVersionRef.current !== rescueSessionVersion) {
        return
      }
      setMessages((prev) => upsertAssistantTurnMessage(prev, {
        turnId,
        content: assistantContent,
        traceId,
        terminalState: 'turn_save_failed',
        terminalMessage: `This response is shown above, but it could not be saved to chat history: ${errorMessage}`,
        rescueState: 'failed',
      }))
    } finally {
      if (sessionStateVersionRef.current === rescueSessionVersion) {
        delete assistantBuffersRef.current[turnId]
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null
        }
      }
    }
  }, [getAssistantTurnContent])

  const scrollToBottom = () => {
    const container = messagesContainerRef.current
    if (!container) {
      return
    }
    if (typeof container.scrollTo === 'function') {
      container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' })
    } else {
      container.scrollTop = container.scrollHeight
    }
  }

  // Activity describes what is happening now; never replay outdated events.
  const updateProgressMessage = useCallback((message: string) => {
    setProgressMessage(message)
  }, [])

  useEffect(() => {
    scrollToBottom()
  }, [messages])

  useEffect(() => {
    setSessionIdCopied(false)

    if (sessionIdCopyTimeoutRef.current) {
      clearTimeout(sessionIdCopyTimeoutRef.current)
      sessionIdCopyTimeoutRef.current = null
    }
  }, [normalizedSessionId])

  useEffect(() => {
    if (storageUserIdRef.current === storageUserId) {
      return
    }

    storageUserIdRef.current = storageUserId
    messageStorageUserIdRef.current = null
    restoredSessionRef.current = null
    sessionTraceIds.current = []
    latestMessagesRef.current = []
    invalidateTurnRuntimeState()
    readingUpdateSeqRef.current += 1
    pendingReadingSavesRef.current.clear()
    readingSaveTailRef.current = Promise.resolve()
    lastSettledReadingSaveRef.current = { seq: 0, ok: true, error: null }
    const emptyReading: SessionReadingPreference = {
      sessionId: null,
      boundDocumentId: null,
      customized: false,
      documentId: null,
      fileIds: null,
    }
    consumedRestoredSessionReadingRef.current = null
    readingPreferenceRef.current = emptyReading
    lastConfirmedReadingRef.current = emptyReading
    setReadingPreference(emptyReading)
    setReadingSaveError(null)
    setMessages([])
    setActiveDocument(null)
    setProgressMessage('')

    if (persistTimeoutRef.current) {
      clearTimeout(persistTimeoutRef.current)
      persistTimeoutRef.current = null
    }
  }, [invalidateTurnRuntimeState, storageUserId])

  // Hydrate each durable transcript exactly once for its session. It replaces
  // whatever the previous session left behind, and later live messages are
  // never overwritten by a transcript that was already consumed.
  useEffect(() => {
    if (
      !restoredTranscript
      || restoredTranscript === consumedRestoredTranscriptRef.current
      || restoredTranscript.sessionId !== propSessionId
    ) {
      return
    }

    consumedRestoredTranscriptRef.current = restoredTranscript
    restoredSessionRef.current = propSessionId
    messageStorageUserIdRef.current = storageUserId
    setMessages(toRestoredMessages(restoredTranscript))
  }, [propSessionId, restoredTranscript, storageUserId])

  // If session arrives after mount (or changes), restore persisted messages once per session.
  useEffect(() => {
    if (!propSessionId || messages.length > 0 || restoredSessionRef.current === propSessionId) return

    restoredSessionRef.current = propSessionId
    const restored = loadMessagesFromStorage(chatStorageKeys, propSessionId)
    if (restored.length > 0) {
      messageStorageUserIdRef.current = storageUserId
      setMessages(restored)
    }
  }, [chatStorageKeys, propSessionId, messages.length, storageUserId])

  useEffect(() => {
    if (
      !restoredSessionReading
      || restoredSessionReading === consumedRestoredSessionReadingRef.current
      || restoredSessionReading.sessionId !== propSessionId
    ) {
      return
    }

    consumedRestoredSessionReadingRef.current = restoredSessionReading
    readingUpdateSeqRef.current += 1
    pendingReadingSavesRef.current.clear()
    readingSaveTailRef.current = Promise.resolve()
    lastSettledReadingSaveRef.current = { seq: 0, ok: true, error: null }
    readingPreferenceRef.current = restoredSessionReading
    lastConfirmedReadingRef.current = restoredSessionReading
    setReadingPreference(restoredSessionReading)
    setReadingSaveError(null)
  }, [propSessionId, restoredSessionReading])

  useEffect(() => {
    if (previousSessionIdRef.current === propSessionId) {
      return
    }

    previousSessionIdRef.current = propSessionId
    invalidateTurnRuntimeState()
    clearProgressState()
    const nextReading: SessionReadingPreference = (
      restoredSessionReading && restoredSessionReading.sessionId === propSessionId
    )
      ? restoredSessionReading
      : {
          sessionId: propSessionId,
          boundDocumentId: null,
          customized: false,
          documentId: null,
          fileIds: null,
        }
    if (restoredSessionReading && restoredSessionReading.sessionId === propSessionId) {
      consumedRestoredSessionReadingRef.current = restoredSessionReading
    }
    readingUpdateSeqRef.current += 1
    pendingReadingSavesRef.current.clear()
    readingSaveTailRef.current = Promise.resolve()
    lastSettledReadingSaveRef.current = { seq: 0, ok: true, error: null }
    readingPreferenceRef.current = nextReading
    lastConfirmedReadingRef.current = nextReading
    setReadingPreference(nextReading)
    setReadingSaveError(null)
  }, [clearProgressState, invalidateTurnRuntimeState, propSessionId, restoredSessionReading])

  // Persist messages to localStorage whenever they change (debounced to avoid rapid writes during streaming)
  useEffect(() => {
    if (!propSessionId || messages.length === 0) return

    if (persistTimeoutRef.current) {
      clearTimeout(persistTimeoutRef.current)
      persistTimeoutRef.current = null
    }

    persistTimeoutRef.current = setTimeout(() => {
      persistMessagesToStorage(messages, propSessionId)
      persistTimeoutRef.current = null
    }, 500) // 500ms debounce to avoid excessive writes during streaming

    return () => {
      if (persistTimeoutRef.current) {
        clearTimeout(persistTimeoutRef.current)
        persistTimeoutRef.current = null
      }
    }
  }, [messages, propSessionId, persistMessagesToStorage])

  useEffect(() => {
    if (messages.length === 0) {
      messageStorageUserIdRef.current = storageUserId
      latestSessionIdRef.current = propSessionId
    }
  }, [messages.length, propSessionId, storageUserId])

  // Flush latest chat state on unmount so navigation does not lose pending debounced updates.
  useEffect(() => {
    return () => {
      if (sessionIdCopyTimeoutRef.current) {
        clearTimeout(sessionIdCopyTimeoutRef.current)
        sessionIdCopyTimeoutRef.current = null
      }

      if (persistTimeoutRef.current) {
        clearTimeout(persistTimeoutRef.current)
        persistTimeoutRef.current = null
      }
      persistMessagesToStorage(latestMessagesRef.current, latestSessionIdRef.current)
    }
  }, [persistMessagesToStorage])

  useEffect(() => {
    if (isLoading) {
      scrollToBottom()
    }
  }, [isLoading])

  // Process SSE events from useChatStream hook
  useEffect(() => {
    // Process only events this shared stream has not already rendered. The cursor
    // lives with useChatStream so route remounts do not replay old deltas.
    const startIndex = Math.min(processedEventCount, events.length)
    const newEvents = events.slice(startIndex)

    newEvents.forEach((parsed: ChatStreamEvent) => {
      const eventSessionId = getStreamEventSessionId(parsed)
      if (eventSessionId && propSessionId && eventSessionId !== propSessionId) {
        debug.log('[SSE] Ignoring event for stale session:', {
          eventType: parsed.type,
          eventSessionId,
          activeSessionId: propSessionId,
        })
        return
      }

      const turnId = getEventTurnId(parsed) ?? activeTurnIdRef.current
      const messageTimestamp = extractEventTimestamp(parsed) ?? new Date()
      debug.log('[SSE] Processing event:', parsed.type, parsed)

      // RUN_STARTED
      if (parsed.type === 'RUN_STARTED') {
        if (turnId) {
          activeTurnIdRef.current = turnId
        }
        updateProgressMessage('Starting...')
        // Capture trace_id early so it's available for STOP_CONFIRMED
        if (parsed.trace_id && !sessionTraceIds.current.includes(parsed.trace_id)) {
          debug.log('[TRACE] Captured trace ID from RUN_STARTED:', parsed.trace_id)
          sessionTraceIds.current.push(parsed.trace_id)
        }
        return
      }

      // Capture trace_id for feedback
      if (parsed.trace_id) {
        // Add to session-wide trace IDs
        if (!sessionTraceIds.current.includes(parsed.trace_id)) {
          debug.log('[TRACE] Captured trace ID:', parsed.trace_id)
          sessionTraceIds.current.push(parsed.trace_id)
        }

        setMessages((prev) => withTraceIdOnAssistantTurn(prev, parsed.trace_id, turnId))
      }

      if (parsed.type === 'STOP_CONFIRMED') {
        const stopMessage =
          normalizeOptionalText(parsed.details?.message)
          ?? 'Interaction stopped by user'
        clearProgressState()

        if (turnId) {
          const content = getAssistantTurnContent(turnId) || stopMessage
          setMessages((prev) => upsertAssistantTurnMessage(prev, {
            turnId,
            content,
            timestamp: messageTimestamp,
            traceId: parsed.trace_id,
            terminalState: 'turn_interrupted',
            terminalMessage: stopMessage,
            rescueState: null,
          }))
          delete assistantBuffersRef.current[turnId]
          if (activeTurnIdRef.current === turnId) {
            activeTurnIdRef.current = null
          }
          return
        }

        setMessages((prev) => [
          ...prev,
          {
            role: 'assistant',
            content: stopMessage,
            timestamp: messageTimestamp,
            id: `msg-${Date.now()}`,
            traceIds: mergeTraceIds([...sessionTraceIds.current], parsed.trace_id),
            terminalState: 'turn_interrupted',
            terminalMessage: stopMessage,
            rescueState: null,
          },
        ])
        return
      }

      if (parsed.type === 'RUN_ERROR') {
        const runErrorMessage =
          normalizeOptionalText(parsed.message)
          ?? normalizeOptionalText(parsed.error)
          ?? normalizeOptionalText(parsed.details?.message)
          ?? 'The chat run encountered an unexpected error.'
        clearProgressState()

        if (!turnId) {
          setMessages((prev) => [
            ...prev,
            {
              role: 'assistant',
              content: runErrorMessage,
              timestamp: messageTimestamp,
              id: `msg-${Date.now()}`,
              traceIds: mergeTraceIds([...sessionTraceIds.current], parsed.trace_id),
              terminalState: 'turn_failed',
              terminalMessage: runErrorMessage,
              rescueState: null,
            },
          ])
          return
        }

        setMessages((prev) => {
          const existingIndex = findAssistantMessageIndex(prev, turnId)
          const bufferedContent = normalizeOptionalText(assistantBuffersRef.current[turnId])
            ?? normalizeOptionalText(prev[existingIndex]?.content)
          const content = getAssistantTurnContent(turnId) || bufferedContent || runErrorMessage

          return upsertAssistantTurnMessage(prev, {
            turnId,
            content,
            timestamp: messageTimestamp,
            traceId: parsed.trace_id,
            terminalState: 'turn_failed',
            terminalMessage: runErrorMessage,
            rescueState: null,
          })
        })
        delete assistantBuffersRef.current[turnId]
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null
        }
        return
      }

      if (
        parsed.type === 'turn_completed'
        || parsed.type === 'turn_interrupted'
        || parsed.type === 'turn_failed'
        || parsed.type === 'turn_save_failed'
        || parsed.type === 'session_gone'
      ) {
        clearProgressState()

        if (parsed.type === 'turn_completed') {
          if (!turnId) {
            return
          }

          setMessages((prev) => {
            if (findAssistantMessageIndex(prev, turnId) === -1) {
              return prev
            }

            return upsertAssistantTurnMessage(prev, {
              turnId,
              traceId: parsed.trace_id,
              timestamp: messageTimestamp,
              terminalState: 'turn_completed',
              terminalMessage: null,
              rescueState: null,
            })
          })
          delete assistantBuffersRef.current[turnId]
          if (activeTurnIdRef.current === turnId) {
            activeTurnIdRef.current = null
          }
          return
        }

        const terminalState = parsed.type
        const terminalMessage =
          normalizeOptionalText(parsed.message)
          ?? getTerminalTurnDefaultMessage(terminalState)

        if (!turnId) {
          setMessages((prev) => [
            ...prev,
            {
              role: 'assistant',
              content: terminalMessage,
              timestamp: messageTimestamp,
              id: `msg-${Date.now()}`,
              traceIds: mergeTraceIds([...sessionTraceIds.current], parsed.trace_id),
              terminalState,
              terminalMessage: terminalMessage,
              rescueState: terminalState === 'turn_save_failed' ? 'failed' : null,
            },
          ])
          return
        }

        const content = getAssistantTurnContent(turnId) || terminalMessage

        if (terminalState === 'turn_save_failed') {
          setMessages((prev) => upsertAssistantTurnMessage(prev, {
            turnId,
            content,
            timestamp: messageTimestamp,
            traceId: parsed.trace_id,
            terminalState: 'turn_save_failed',
            terminalMessage: terminalMessage,
            rescueState: parsed.assistant_rescue_allowed === false ? 'failed' : 'pending',
          }))
          const activeSessionId = eventSessionId ?? propSessionId
          if (activeSessionId && parsed.assistant_rescue_allowed !== false) {
            void handleAssistantRescue(activeSessionId, turnId, parsed.trace_id)
          } else {
            setMessages((prev) => upsertAssistantTurnMessage(prev, {
              turnId,
              content,
              timestamp: messageTimestamp,
              traceId: parsed.trace_id,
              terminalState: 'turn_save_failed',
              terminalMessage: terminalMessage,
              rescueState: 'failed',
            }))
          }
          return
        }

        setMessages((prev) => upsertAssistantTurnMessage(prev, {
          turnId,
          content,
          timestamp: messageTimestamp,
          traceId: parsed.trace_id,
          terminalState,
          terminalMessage: terminalMessage,
          rescueState: null,
        }))
        delete assistantBuffersRef.current[turnId]
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null
        }
        return
      }

      // T026: Filter audit events for chat progress display
      if (shouldShowInChat(parsed.type, parsed.details)) {
        const friendlyMessage = getFriendlyProgressMessage(parsed)
        debug.log('[AUDIT->CHAT] Showing filtered audit event in chat progress:', parsed.type, friendlyMessage)
        const needsAttention = ['DOMAIN_SKIPPED', 'PENDING_USER_INPUT', 'DOMAIN_WARNING'].includes(parsed.type)
        if (!needsAttention) updateProgressMessage(friendlyMessage)
        if (needsAttention && parsed.details?.reason !== 'bulk_guardrail') {
          setLimitNotices(prev => prev.includes(friendlyMessage) ? prev : [...prev, friendlyMessage])
        }

        if (
          parsed.details?.reason === 'bulk_guardrail'
          && (parsed.type === 'DOMAIN_SKIPPED' || parsed.type === 'PENDING_USER_INPUT' || parsed.type === 'DOMAIN_WARNING')
        ) {
          setRefinePrompt(parsed.details?.message || 'Please provide a limit or species filter to continue.')
        }

        const appliedLimit = parsed.details?.applied_limit
        const warnings = parsed.details?.warnings
        if (appliedLimit || warnings) {
          const warningText = Array.isArray(warnings) ? warnings.join('; ') : (warnings || '')
          const notice = `Applied limit: ${appliedLimit ?? 'n/a'}${warningText ? ` | Warnings: ${warningText}` : ''}`
          setLimitNotices((prev) => prev.includes(notice) ? prev : [...prev, notice])
        }

        return
      }

      if (parsed.type === 'PROGRESS') {
        debug.log('[PROGRESS] Received progress event:', parsed.message)
        updateProgressMessage(parsed.message || 'Processing...')
        return
      }

      if (parsed.type === 'VALIDATION_REVIEW_STATUS' && turnId && parsed.validation_review) {
        setMessages((prev) => prev.map((message) =>
          message.role === 'assistant' && message.turnId === turnId
            ? { ...message, validationReview: parsed.validation_review, validationReviewSnapshot: false } : message))
        return
      }

      if (isNonRenderedMetadataEvent(parsed.type)) {
        debug.log('[CHAT DEBUG] Received non-rendered chat metadata event', {
          type: parsed.type,
          chunk_id: parsed.chunk_id,
          document_id: parsed.document_id,
          active_document_id: activeDocument?.id,
        })
        return
      }

      // TEXT_MESSAGE_CONTENT
      const messageContent = parsed.content || parsed.delta
      if (messageContent && parsed.type === 'TEXT_MESSAGE_CONTENT') {
        if (turnId) {
          activeTurnIdRef.current = turnId
          const previousContent = assistantBuffersRef.current[turnId] ?? getAssistantTurnContent(turnId)
          const nextContent = parsed.observer_reconcile
            ? String(messageContent)
            : `${previousContent}${messageContent}`
          assistantBuffersRef.current[turnId] = nextContent

          setMessages((prev) => upsertAssistantTurnMessage(prev, {
            turnId,
            content: nextContent,
            timestamp: messageTimestamp,
            traceId: parsed.trace_id,
            terminalState: null,
            terminalMessage: null,
            rescueState: null,
          }))
          return
        }

        setMessages((prev) => {
          const lastMsg = prev[prev.length - 1]
          if (lastMsg && lastMsg.role === 'assistant' && lastMsg.type !== 'reading_changed') {
            return [
              ...prev.slice(0, -1),
              { ...lastMsg, content: `${lastMsg.content}${messageContent}` },
            ]
          }

          return [
            ...prev,
            {
              role: 'assistant',
              content: messageContent,
              timestamp: messageTimestamp,
              id: `msg-${Date.now()}`,
              traceIds: mergeTraceIds([], parsed.trace_id),
            },
          ]
        })
        return
      }

      // CHAT_OUTPUT_READY - flow chat output is finalized in a tool call
      // Emit an assistant message so the user sees the actual flow result text.
      if (parsed.type === 'CHAT_OUTPUT_READY' && parsed.details) {
        const outputText = String(parsed.details.output || parsed.details.output_preview || '').trim()
        const setAsideNotice = readChatSetAsideNotice(parsed.details)
        if (outputText) {
          if (turnId) {
            const formatterNodeId = String(parsed.details.formatter_node_id || '').trim()
            const outputIdentity = formatterNodeId
              ? `${formatterNodeId}:${outputText}`
              : `output:${outputText}`
            const existingOutputs = flowChatOutputsRef.current[turnId]
            if (existingOutputs?.identities.has(outputIdentity)) {
              return
            }
            const combinedOutput = existingOutputs
              ? mergeFlowChatOutputs(existingOutputs.content, outputText)
              : outputText
            flowChatOutputsRef.current[turnId] = {
              content: combinedOutput,
              identities: new Set([
                ...(existingOutputs?.identities ?? []),
                outputIdentity,
              ]),
            }
            const currentMessages = latestMessagesRef.current
            const currentFlowIndex = findAssistantMessageIndex(currentMessages, turnId)
            const currentFlowMessage = currentFlowIndex >= 0 ? currentMessages[currentFlowIndex] : null
            const restoredFlowAlreadyContainsOutput = (
              currentFlowMessage?.role === 'flow'
              && currentFlowMessage.content.includes(outputText)
            )
            if (!restoredFlowAlreadyContainsOutput) {
              assistantBuffersRef.current[turnId] = combinedOutput
            }
            setMessages((prev) => {
              const existingIndex = findAssistantMessageIndex(prev, turnId)
              const existingMessage = existingIndex >= 0 ? prev[existingIndex] : null
              const contentToWrite = (
                existingMessage?.role === 'flow'
                && existingMessage.content.includes(outputText)
              )
                ? existingMessage.content
                : combinedOutput
              const next = upsertAssistantTurnMessage(prev, {
                turnId,
                content: contentToWrite,
                timestamp: messageTimestamp,
                traceId: parsed.trace_id,
                terminalState: null,
                terminalMessage: null,
                rescueState: null,
              })
              return setAsideNotice ? addAssistantSetAsideNotice(next, turnId, setAsideNotice) : next
            })
          } else {
            setMessages((prev) => {
              const lastMsg = prev[prev.length - 1]
              if (lastMsg?.role === 'assistant' && lastMsg.content.trim() === outputText) {
                return prev
              }
              return [
                ...prev,
                {
                  role: 'assistant',
                  content: outputText,
                  timestamp: messageTimestamp,
                  id: `msg-${Date.now()}`,
                  traceIds: [...sessionTraceIds.current],
                  ...(setAsideNotice ? { setAsideNotices: [setAsideNotice] } : {}),
                },
              ]
            })
          }
        }
        return
      }

      // CURATION_HANDOFF_READY - attach prepared curation review session link(s) to the turn
      if (parsed.type === 'CURATION_HANDOFF_READY') {
        const curationHandoff = extractCurationHandoffFromEvent(parsed)
        if (!curationHandoff) {
          return
        }
        debug.log('[CURATION_HANDOFF_READY] Curation review sessions ready:', curationHandoff.reviewSessionIds)
        setMessages((prev) => withCurationHandoff(prev, curationHandoff, {
          turnId,
          timestamp: messageTimestamp,
          traceId: parsed.trace_id,
        }))
        return
      }

      // FILE_READY - create a file download message
      if (parsed.type === 'FILE_READY' && parsed.details) {
        const fileData: FileInfo = {
          file_id: parsed.details.file_id,
          filename: parsed.details.filename,
          format: parsed.details.format,
          size_bytes: parsed.details.size_bytes,
          mime_type: parsed.details.mime_type,
          download_url: parsed.details.download_url,
          created_at: parsed.details.created_at,
          formatter_node_id: parsed.details.formatter_node_id,
          source_node_id: parsed.details.source_node_id,
          formatter_label: parsed.details.formatter_label,
          source_label: parsed.details.source_label,
          source_extraction_result_ids: parsed.details.source_extraction_result_ids,
          source_keys: parsed.details.source_keys,
          source_envelope_ids: parsed.details.source_envelope_ids,
          flow_run_id: typeof parsed.details.flow_run_id === 'string' ? parsed.details.flow_run_id : undefined,
          document_id: typeof parsed.details.document_id === 'string' ? parsed.details.document_id : undefined,
          set_aside: readOutputSetAside(parsed.details.set_aside) ?? undefined,
        }
        debug.log('[FILE_READY] File ready for download:', fileData.filename)

        const fileMessageId = `file-${fileData.file_id}-${fileData.formatter_node_id ?? 'formatter'}`
        const incomingFormatterNodeId = fileData.formatter_node_id ?? ''
        setMessages(prev => {
          const nextMessage: Message = {
            role: 'assistant',
            content: `File ready: ${fileData.filename}`,
            timestamp: messageTimestamp,
            id: fileMessageId,
            turnId: turnId ?? undefined,
            type: 'file_download',
            fileData,
            traceIds: mergeTraceIds([...sessionTraceIds.current], parsed.trace_id),
          }
          const existingIndex = prev.findIndex(
            message =>
              message.type === 'file_download'
              && message.fileData?.file_id === fileData.file_id
              && (message.fileData?.formatter_node_id ?? '') === incomingFormatterNodeId
              && (turnId ? message.turnId === turnId : !message.turnId),
          )
          if (existingIndex === -1) {
            return [...prev, nextMessage]
          }
          const existing = prev[existingIndex]
          const updated = [...prev]
          updated[existingIndex] = {
            ...existing,
            ...nextMessage,
            id: existing.id,
            traceIds: mergeTraceIds(existing.traceIds ?? [], parsed.trace_id),
          }
          return updated
        })
        return
      }

      if (parsed.type === 'FLOW_STEP_EVIDENCE') {
        const flowStepEvidence = extractFlowStepEvidenceDetails(parsed)
        if (!flowStepEvidence) {
          console.warn('[Chat] Ignoring malformed FLOW_STEP_EVIDENCE event payload', parsed)
          return
        }

        const messageTimestamp = extractEventTimestamp(parsed)
        if (!messageTimestamp) {
          console.warn('[Chat] Ignoring FLOW_STEP_EVIDENCE event without a valid timestamp', parsed)
          return
        }

        setMessages(prev => withFlowStepEvidenceMessage(
          prev,
          flowStepEvidence,
          messageTimestamp,
        ))
        return
      }

      if (parsed.type === 'evidence_summary') {
        const hasExplicitEvidenceList = Array.isArray(parsed.evidence_records)
        const evidenceRecords = extractEvidenceRecords(parsed.evidence_records)
        const curationSupport = extractEvidenceCurationSupport(parsed)
        if (!hasExplicitEvidenceList && !curationSupport?.supported) {
          return
        }

        const reviewAndCurateTarget = curationSupport?.supported
          ? buildEvidenceReviewAndCurateTarget(
              activeDocument?.id,
              propSessionId,
              curationSupport.adapterKey ? [curationSupport.adapterKey] : undefined,
            )
          : null

        setMessages(prev => withEvidenceRecords(prev, evidenceRecords, {
          turnId,
          reviewAndCurateTarget,
          evidenceCurationSupported: curationSupport?.supported ?? null,
          evidenceCurationAdapterKey: curationSupport?.adapterKey ?? null,
        }))
      }
    })

    markEventsProcessed(eventStreamVersion, events.length)
  }, [
    events,
    activeDocument,
    clearProgressState,
    eventStreamVersion,
    getAssistantTurnContent,
    handleAssistantRescue,
    markEventsProcessed,
    processedEventCount,
    propSessionId,
    updateProgressMessage,
  ])

  useEffect(() => {
    if (!activeDocument?.id || !propSessionId) {
      return
    }

    setMessages(prev => withMissingEvidenceReviewAndCurateTargets(
      prev,
      activeDocument.id,
      propSessionId,
    ))
  }, [activeDocument?.id, propSessionId, restoredTranscript])

  // Update conversation status when messages change (to update memory counter)
  useEffect(() => {
    const updateConversationStatus = async () => {
      try {
        const response = await fetch('/api/chat/conversation')
        if (response.ok) {
          const data = await response.json()
          setConversationStatus(data)
        }
      } catch (error) {
        console.warn('Failed to fetch conversation status', error)
      }
    }

    // Only update if we have messages and the last message is from assistant
    // (indicating a response was just completed)
    const lastMessage = messages[messages.length - 1]
    if (lastMessage && lastMessage.role === 'assistant' && lastMessage.type !== 'reading_changed') {
      updateConversationStatus()
    }
  }, [messages.length])

  // Session management is now handled by parent (HomePage)
  // Just use the prop value directly

  useEffect(() => {
    let isActive = true

    // Check Weaviate and Curation DB connection status
    const checkHealth = async () => {
      try {
        const response = await fetch('/health/deep')
        if (!response.ok) {
          throw new Error(`Health check failed with status ${response.status}`)
        }
        const data = await response.json()
        setWeaviateConnected(data?.services?.weaviate === 'connected')
        setShowCurationDbWarning(shouldShowCurationDbWarning(data?.services?.curation_db))
      } catch {
        setWeaviateConnected(false)
        setShowCurationDbWarning(true)
      }
    }
    checkHealth()

    // Check conversation status
    const checkConversationStatus = async () => {
      try {
        const response = await fetch('/api/chat/conversation')
        if (response.ok) {
          const data = await response.json()
          setConversationStatus(data)
        }
      } catch (error) {
        console.warn('Failed to fetch conversation status', error)
      }
    }
    checkConversationStatus()

    // Check every 30 seconds
    const interval = setInterval(() => {
      checkHealth()
      checkConversationStatus()
    }, 30000)

    const fetchActiveDocument = async () => {
      const operation = beginDocumentOperation()
      debug.log('[Chat] fetchActiveDocument called')
      try {
        await rehydrateChatDocumentFromSource({
          loadDocument: async () => {
            const response = await fetch('/api/chat/document', { signal: operation.signal })
            if (!response.ok) {
              console.error('[Chat] fetchActiveDocument failed:', response.status)
              throw new Error('Failed to fetch active document')
            }
            const payload = await response.json()
            debug.log('[Chat] fetchActiveDocument response:', payload)

            if (payload?.active && payload.document) {
              debug.log('[Chat] fetchActiveDocument: Found active document:', payload.document.filename)
              return payload.document as ActiveDocument
            }

            debug.log('[Chat] fetchActiveDocument: No active document from backend')
            return null
          },
          chatStorageKeys,
          ownerToken: HOME_PDF_VIEWER_OWNER,
          operation,
          onDocument: async (activeDocument) => {
            if (!isActive || !operation.ownsLatest()) {
              return false
            }

            debug.log(
              '[Chat] Setting active document:',
              activeDocument.filename || activeDocument.id,
            )
            setActiveDocument(activeDocument)
            publishDocumentContext(activeDocument, operation)
            debug.log('[PDF RESTORE] Restoring active document to PDF viewer:', activeDocument.filename)
          },
          onMissingDocument: async () => {
            if (!isActive || !operation.ownsLatest()) {
              return
            }
            // The latest-intent check above protects newer selections. A browser
            // cache must never override an authoritative empty selection.
            setActiveDocument(null)
            publishDocumentContext(null, operation)
            clearStoredActiveDocument()
          },
        })
      } catch (error) {
        if (!operation.ownsLatest()) {
          return
        }
        console.error('[Chat] fetchActiveDocument error:', error)
      }
    }

    debug.log('[Chat] Calling fetchActiveDocument on mount')
    fetchActiveDocument()

    const documentChangeHandler = async (event: Event) => {
      const operation = beginDocumentOperation()
      debug.log('[Chat] chat-document-changed event received', event)
      const customEvent = event as CustomEvent
      const detail = customEvent.detail || {}
      debug.log('[Chat] Event detail:', detail)

      if (!isActive || !operation.ownsLatest()) {
        return
      }
      setIsUnloadingPDF(false)

      if (detail?.active && detail.document) {
        debug.log('[Chat] Setting active document:', detail.document.filename || detail.document.id)
        setActiveDocument(detail.document)

        // Reset chat when loading a new document - old conversation context is no longer relevant
        debug.log('[Chat] Resetting chat for new document')
        try {
          const resetResponse = await fetch('/api/chat/conversation/reset', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: operation.signal,
          })
          if (!resetResponse.ok) throw new Error('Could not prepare a new chat for this document.')
          const resetData = await resetResponse.json()
          if (!isActive || !operation.ownsLatest()) {
            return
          }
          debug.log('[Chat] Conversation reset for new document:', resetData)
          // Propagate new session ID
          const nextSessionId = normalizeOptionalText(resetData.session_id)
          if (!nextSessionId) throw new Error('Document load did not return a chat session.')
          onSessionChange?.(nextSessionId)
          publishDocumentContext(detail.document, operation, nextSessionId)
          // Clear messages from UI and localStorage
          latestMessagesRef.current = []
          setMessages([])
          clearStoredMessages()
          sessionTraceIds.current = []
        } catch (resetError) {
          if (!operation.ownsLatest()) {
            return
          }
          console.error('[Chat] Failed to reset conversation for new document:', resetError)
          failDocumentLoad({
            documentId: detail.document.id,
            filename: detail.document.filename,
            message: 'The paper could not be connected to a new chat. Please load it again from Documents.',
          })
          return
        }

        // Load the PDF in the viewer when document changes
        try {
          debug.log('[Chat] Fetching PDF metadata for:', detail.document.id)
          await restoreDocumentToPdfViewer(detail.document, operation)

          if (isActive && operation.ownsLatest()) {
            debug.log('[Chat] Loading PDF in viewer after document change:', detail.document.filename)
            completeDocumentLoad({
              documentId: detail.document.id,
              filename: detail.document.filename,
              message: `${detail.document.filename ?? 'Document'} loaded for chat.`,
            })
          }
        } catch (pdfError) {
          console.warn('[Chat] Unable to load PDF viewer after document change:', pdfError)
          if (isActive && operation.ownsLatest()) {
            failDocumentLoad({
              documentId: detail.document.id,
              filename: detail.document.filename,
              message: `Paper loaded for chat, but the viewer could not show it. ${pdfError instanceof Error ? pdfError.message : 'Please retry from Documents.'}`,
            })
          }
        }
      } else {
        debug.log('[Chat] Clearing active document')
        setActiveDocument(null)
        publishDocumentContext(null, operation)
        clearStoredActiveDocument()
      }
    }

    debug.log('[Chat] Setting up chat-document-changed event listener')
    window.addEventListener('chat-document-changed', documentChangeHandler)

    return () => {
      isActive = false
      invalidateChatDocumentIntent(documentOperationRef.current)
      documentOperationRef.current = null
      window.removeEventListener('chat-document-changed', documentChangeHandler)
      clearInterval(interval)
    }
  }, [
    clearStoredActiveDocument,
    clearStoredMessages,
    beginDocumentOperation,
    publishDocumentContext,
    onSessionChange,
    restoreDocumentToPdfViewer,
  ])

  const handleCopyMessage = (text: string) => {
    copyText(text).then(() => {
      // Optional: You could show a toast notification here
      debug.log('Message copied to clipboard')
    }).catch(err => {
      console.error('Failed to copy:', err)
    })
  }

  const handleCopySessionId = () => {
    if (!normalizedSessionId) {
      return
    }

    copyText(normalizedSessionId).then(() => {
      setSessionIdCopied(true)

      if (sessionIdCopyTimeoutRef.current) {
        clearTimeout(sessionIdCopyTimeoutRef.current)
      }

      sessionIdCopyTimeoutRef.current = setTimeout(() => {
        setSessionIdCopied(false)
        sessionIdCopyTimeoutRef.current = null
      }, 1500)
    }).catch(err => {
      console.error('Failed to copy session ID:', err)
    })
  }

  const handleFeedbackClick = (messageContent: string, messageTraceIds?: string[]) => {
    if (!feedbackSessionId) {
      emitGlobalToast({
        message: 'Start a chat session before submitting feedback.',
        severity: 'error',
      })
      return
    }

    // Use specific message trace IDs when available; otherwise use session IDs.
    const traceIdsToUse = (messageTraceIds && messageTraceIds.length > 0)
      ? messageTraceIds
      : sessionTraceIds.current

    debug.log('[FEEDBACK] Submitting feedback with trace IDs:', traceIdsToUse)
    setFeedbackMessageData({
      content: messageContent,
      traceIds: traceIdsToUse
    })
    setFeedbackDialogOpen(true)
  }

  const handleFeedbackDialogClose = () => {
    setFeedbackDialogOpen(false)
    setFeedbackMessageData(null)
  }

  const handleFeedbackSubmit = async (feedback: {
    session_id: string
    curator_id: string
    feedback_text: string
    trace_ids: string[]
  }) => {
    const normalizedSessionId = feedback.session_id.trim()
    if (!normalizedSessionId) {
      throw new Error('Session ID is missing')
    }

    try {
      await submitFeedback({
        ...feedback,
        session_id: normalizedSessionId,
      })
      debug.log('Feedback submitted successfully')
    } catch (error) {
      console.error('Failed to submit feedback:', error)
      throw error // Re-throw to let FeedbackDialog handle the error display
    }
  }

  const handleOpenCurationWorkspace = useCallback(
    async (
      target: CurationWorkspaceLaunchTarget,
      options?: { messageId?: string }
    ) => {
      try {
        const sessionId = await openCurationWorkspace({
          ...target,
          navigate,
        })

        if (options?.messageId) {
          const messageId = options.messageId
          setMessages(prev => withUpdatedReviewAndCurateSessionId(prev, messageId, sessionId))
        }

        return sessionId
      } catch (error) {
        emitGlobalToast({
          message: error instanceof Error ? error.message : 'Failed to open the curation workspace.',
          severity: 'error',
        })
        return null
      }
    },
    [navigate]
  )

  const handleOpenPrepDialog = async () => {
    if (!propSessionId) {
      setPrepStatus({
        kind: 'error',
        message: 'Start a chat session before preparing for curation.',
      })
      return
    }

    setPrepDialogOpen(true)
    setPrepDialogError(null)
    prepPreviewBaselineRef.current = null
    setPrepPreview(null)
    setIsLoadingPrepPreview(true)

    try {
      const preview = await fetchCurationPrepPreview(propSessionId)
      const previewDocId = preview.document_id ?? activeDocumentIdRef.current
      prepPreviewBaselineRef.current = {
        documentId: previewDocId,
        networkFetchSeq: paperFilesNetworkFetchSeqRef.current,
      }
      setPrepPreview(preview)
      if (
        (preview.pending_supplements?.length ?? 0) > 0
        && previewDocId
        && previewDocId === activeDocumentIdRef.current
      ) {
        paperFiles.refetch()
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Failed to load curation scope.'
      setPrepDialogError(message)
    } finally {
      setIsLoadingPrepPreview(false)
    }
  }

  const handleClosePrepDialog = () => {
    if (isPreparingCuration) {
      return
    }

    setPrepDialogOpen(false)
    setPrepDialogError(null)
    prepPreviewBaselineRef.current = null
    setPrepPreview(null)
    setIsLoadingPrepPreview(false)
  }

  const handleRefreshPrepPreview = useCallback(async () => {
    if (!propSessionId) {
      return
    }
    setPrepDialogError(null)
    const preview = await fetchCurationPrepPreview(propSessionId)
    const previewDocId = preview.document_id ?? activeDocumentIdRef.current
    prepPreviewBaselineRef.current = {
      documentId: previewDocId,
      networkFetchSeq: paperFilesNetworkFetchSeqRef.current,
    }
    setPrepPreview(preview)
    if (
      (preview.pending_supplements?.length ?? 0) > 0
      && previewDocId
      && previewDocId === activeDocumentIdRef.current
    ) {
      paperFiles.refetch()
    }
  }, [paperFiles.refetch, propSessionId])

  const handleConfirmPrep = useCallback(async () => {
    if (!propSessionId || !prepPreview) {
      setPrepDialogError('Curation scope is not available yet.')
      return
    }

    setIsPreparingCuration(true)
    setPrepDialogError(null)
    setPrepStatus({
      kind: 'info',
      message: 'Preparing candidate annotations for curation review...',
    })

    try {
      const result = await runCurationPrep({
        session_id: propSessionId,
        adapter_keys: prepPreview.adapter_keys,
      })

      const warningText = result.warnings.length > 0
        ? ` Warnings: ${result.warnings.join(' ')}`
        : ''
      const multiSessionNote = result.prepared_sessions.length > 1
        ? ' Additional prepared sessions are available in Curation Inventory.'
        : ''
      const prepSummary = `${result.summary_text}${warningText}${multiSessionNote}`.trim()
      const targetDocumentId = result.document_id ?? null
      const primaryPreparedSession = result.prepared_sessions[0] ?? null
      const reviewAndCurateTarget = primaryPreparedSession
        ? {
            sessionId: primaryPreparedSession.session_id,
            documentId: targetDocumentId,
            originSessionId: propSessionId,
            adapterKeys: [primaryPreparedSession.adapter_key],
          }
        : targetDocumentId
          ? {
              documentId: targetDocumentId,
              originSessionId: propSessionId,
              adapterKeys: result.adapter_keys,
            }
          : null
      const prepMessageId = `prep-${Date.now()}`

      setPrepStatus(null)
      setPrepDialogOpen(false)
      setPrepPreview(null)
      setMessages(prev => [
        ...prev,
        {
          role: 'assistant',
          content: prepSummary,
          timestamp: new Date(),
          id: prepMessageId,
          reviewAndCurateTarget,
        },
      ])

      if (result.prepared_sessions.length > 1) {
        const primaryAdapterLabel = humanizeAdapterKey(primaryPreparedSession.adapter_key)
        const additionalSessionCount = result.prepared_sessions.length - 1
        emitGlobalToast({
          message: (
            `Prepared ${result.prepared_sessions.length} curation sessions. `
            + `Opening ${primaryAdapterLabel} first; `
            + `${additionalSessionCount} additional prepared session`
            + `${additionalSessionCount === 1 ? ' is' : 's are'} available in Curation Inventory.`
          ),
          severity: 'info',
        })
      }

      if (reviewAndCurateTarget) {
        void handleOpenCurationWorkspace(reviewAndCurateTarget, { messageId: prepMessageId })
      } else {
        emitGlobalToast({
          message: 'Curation prep completed, but there is no active document to review.',
          severity: 'warning',
        })
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Failed to prepare curation scope.'
      setPrepDialogError(message)
      setPrepStatus({
        kind: 'error',
        message,
      })
    } finally {
      setIsPreparingCuration(false)
    }
  }, [activeDocument?.id, handleOpenCurationWorkspace, prepPreview, propSessionId])

  const handleResetConversation = async () => {
    if (!window.confirm('Are you sure you want to reset the chat? This will clear all messages and conversation memory.')) {
      return
    }

    const operation = beginDocumentOperation()
    setIsResetting(true)
    setLimitNotices([])
    try {
      const response = await fetch('/api/chat/conversation/reset', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
      })

      if (response.ok) {
        const data = await response.json()
        if (!operation.ownsLatest()) return
        debug.log('Conversation reset:', data)
        const nextSessionId = normalizeOptionalText(data.session_id)

        if (!nextSessionId) {
          throw new Error('Reset response did not include a replacement session ID.')
        }

        if (storageUserId && propSessionId) {
          clearChatRenderCacheForSession(storageUserId, propSessionId)
        }
        if (storageUserId) {
          clearChatRenderCacheForSession(storageUserId, nextSessionId)
        }

        invalidateTurnRuntimeState()

        if (onSessionChange) {
          debug.log('[Session Reset] Propagating new session ID to HomePage:', nextSessionId)
          onSessionChange(nextSessionId)
        }

        // Clear messages from UI and localStorage
        latestMessagesRef.current = []
        setMessages([])
        clearStoredMessages()
        sessionTraceIds.current = [] // Clear accumulated trace IDs for new session
        setRefinePrompt(null)
        setRefineText('')
        clearProgressState()
        // Reset preserves the server's document selection. The initial lookup may
        // still be pending, so activeDocument can be unresolved rather than empty.
        const documentResponse = await fetch('/api/chat/document', { signal: operation.signal })
        if (!operation.ownsLatest()) return
        if (!documentResponse.ok) {
          throw new Error('Could not verify the selected document after resetting chat.')
        }
        const documentData = await documentResponse.json()
        if (!operation.ownsLatest()) return
        const resetDocument = documentData?.active && documentData.document
          ? documentData.document as ActiveDocument
          : null
        setActiveDocument(resetDocument)
        publishDocumentContext(resetDocument, operation, nextSessionId)
        if (resetDocument) {
          try {
            await restoreDocumentToPdfViewer(resetDocument, operation)
          } catch (error) {
            if (operation.ownsLatest()) console.warn('Could not restore document viewer after reset:', error)
          }
        } else {
          clearStoredActiveDocument()
        }
        if (!operation.ownsLatest()) return

        // Update conversation status
        const statusResponse = await fetch('/api/chat/conversation')
        if (statusResponse.ok) {
          const statusData = await statusResponse.json()
          setConversationStatus(statusData)
        }
      } else {
        console.error('Failed to reset conversation')
        alert('Failed to reset chat. Please try again.')
      }
    } catch (error) {
      console.error('Error resetting conversation:', error)
      alert('An error occurred while resetting the chat.')
    } finally {
      setIsResetting(false)
    }
  }

  const handleUnloadPDF = async () => {
    if (!activeDocument) {
      return
    }

    if (!window.confirm(`Are you sure you want to unload "${activeDocument.filename || 'the active paper'}"? You can reload it later from the Documents panel.`)) {
      return
    }

    const operation = beginDocumentOperation()
    documentUnloadInFlightRef.current = true
    setIsUnloadingPDF(true)
    try {
      const response = await fetch('/api/chat/document', {
        method: 'DELETE',
        signal: operation.signal,
        headers: {
          'X-Chat-Document-Intent-Owner': operation.owner,
          'X-Chat-Document-Intent-Generation': String(operation.generation),
        },
      })

      if (!operation.ownsLatest()) {
        return
      }

      if (response.ok) {
        debug.log('PDF unloaded successfully')

        // Clear from local state
        setActiveDocument(null)
        clearStoredActiveDocument()

        // Dispatch event to notify other components (like PDF viewer)
        window.dispatchEvent(
          new CustomEvent('chat-document-changed', {
            detail: {
              active: false,
              document: null,
              ownerToken: HOME_PDF_VIEWER_OWNER,
            },
          })
        )
      } else {
        console.error('Failed to unload PDF')
        alert('Failed to unload the paper. Please try again.')
      }
    } catch (error) {
      if (!operation.ownsLatest()) {
        return
      }
      console.error('Error unloading PDF:', error)
      alert('An error occurred while unloading the paper.')
    } finally {
      if (operation.ownsLatest()) {
        documentUnloadInFlightRef.current = false
        setIsUnloadingPDF(false)
      }
    }
  }

  const handleReadingSelectionChange = useCallback((nextSelectedFileIds: string[]) => {
    const targetSessionId = normalizeOptionalText(latestSessionIdRef.current)
    const targetDocumentId = activeDocumentIdRef.current
    if (!targetSessionId || !targetDocumentId || isLoading || hasDocumentSessionMismatch) {
      return
    }

    const seq = ++readingUpdateSeqRef.current
    const optimisticPreference: SessionReadingPreference = {
      sessionId: targetSessionId,
      boundDocumentId: readingPreferenceRef.current.boundDocumentId ?? targetDocumentId,
      customized: true,
      documentId: targetDocumentId,
      fileIds: nextSelectedFileIds,
    }
    readingPreferenceRef.current = optimisticPreference
    setReadingPreference(optimisticPreference)
    setReadingSaveError(null)

    const hasPriorConversationMessages = latestMessagesRef.current.some(
      (message) => message.type !== 'reading_changed',
    )
    const recordNotice = hasPriorConversationMessages && nextSelectedFileIds.length > 0

    pendingReadingSavesRef.current.add(seq)
    const queuedUpdate = readingSaveTailRef.current.then(async (): Promise<void> => {
      try {
        if (
          !mountedRef.current
          || normalizeOptionalText(latestSessionIdRef.current) !== targetSessionId
          || activeDocumentIdRef.current !== targetDocumentId
        ) {
          return
        }

        const response = await updateChatSessionReadingFiles({
          sessionId: targetSessionId,
          readingCustomized: true,
          readingFileIds: nextSelectedFileIds,
          documentId: targetDocumentId,
          recordNotice,
        })

        if (
          !mountedRef.current
          || normalizeOptionalText(latestSessionIdRef.current) !== targetSessionId
          || activeDocumentIdRef.current !== targetDocumentId
        ) {
          return
        }

        const confirmedPreference: SessionReadingPreference = {
          sessionId: targetSessionId,
          boundDocumentId:
            response.session.active_document_id
            ?? response.session.reading_document_id
            ?? targetDocumentId,
          customized: Boolean(response.session.reading_customized),
          documentId: response.session.reading_document_id ?? null,
          fileIds: response.session.reading_file_ids ?? null,
        }
        lastConfirmedReadingRef.current = confirmedPreference
        lastSettledReadingSaveRef.current = { seq, ok: true, error: null }

        if (readingUpdateSeqRef.current === seq) {
          readingPreferenceRef.current = confirmedPreference
          setReadingPreference(confirmedPreference)
          setReadingSaveError(null)
        }

        if (response.notice_message) {
          const restoredNotices = buildRestorableChatMessages([response.notice_message])
            .map(sanitizeStoredMessage)
          if (restoredNotices.length > 0) {
            setMessages((prev) => {
              const next = [...prev]
              for (const notice of restoredNotices) {
                if (notice.id && next.some((existing) => existing.id === notice.id)) {
                  continue
                }
                next.push(notice)
              }
              return next
            })
          }
        }
      } catch (error) {
        if (
          !mountedRef.current
          || normalizeOptionalText(latestSessionIdRef.current) !== targetSessionId
          || activeDocumentIdRef.current !== targetDocumentId
        ) {
          return
        }
        const errorMessage = error instanceof Error
          ? error.message
          : 'Failed to update Reading file selection.'
        lastSettledReadingSaveRef.current = { seq, ok: false, error: errorMessage }
        if (readingUpdateSeqRef.current === seq) {
          readingPreferenceRef.current = lastConfirmedReadingRef.current
          setReadingPreference(lastConfirmedReadingRef.current)
          setReadingSaveError(errorMessage)
        }
        emitGlobalToast({
          message: errorMessage,
          severity: 'error',
        })
      } finally {
        pendingReadingSavesRef.current.delete(seq)
      }
    })

    readingSaveTailRef.current = queuedUpdate
  }, [hasDocumentSessionMismatch, isLoading])

  const headerReadingControl = useMemo<ChatHeaderReadingControl | null>(() => {
    if (!activeDocument) {
      return null
    }
    const isReadingControlDisabled = isLoading || !normalizedSessionId || hasDocumentSessionMismatch
    const disabledReason = isLoading
      ? 'Reading cannot be changed while a response is streaming.'
      : !normalizedSessionId
        ? 'Wait for the chat session to finish initializing before changing Reading.'
        : hasDocumentSessionMismatch
          ? 'This session is bound to a different paper. Load the paper into a new chat to change Reading.'
          : undefined
    return {
      readyFiles: paperFiles.readyFiles,
      pendingSupplements: paperFiles.pendingSupplements,
      selectedFileIds: selectedReadingFileIds,
      isLoadingFiles: paperFiles.isLoading,
      filesError: paperFilesErrorMessage,
      saveError: readingSaveError,
      disabled: isReadingControlDisabled,
      disabledReason,
      onChange: handleReadingSelectionChange,
      onRetryLoadFiles: paperFiles.refetch,
    }
  }, [
    activeDocument,
    handleReadingSelectionChange,
    hasDocumentSessionMismatch,
    isLoading,
    normalizedSessionId,
    paperFiles.isLoading,
    paperFiles.pendingSupplements,
    paperFiles.readyFiles,
    paperFiles.refetch,
    paperFilesErrorMessage,
    readingSaveError,
    selectedReadingFileIds,
  ])

  const handleSendMessage = async () => {
    const submittedDraft = inputMessage
    if (!submittedDraft.trim()) return
    if (
      isLoadingRef.current
      || pendingSubmissionRef.current
      || resettingChatRouteRef.current
      || isReadingSendBlocked
      || documentUnloadInFlightRef.current
      || (canStartChatTurn && !canStartChatTurn())
    ) {
      return
    }
    if (!propSessionId) {
      console.error('No session ID available')
      return
    }

    pendingSubmissionRef.current = true
    const expectedDocumentId = activeDocumentIdRef.current
    const expectedDocEpoch = documentMutationEpochRef.current
    try {
      const saveResult = await waitForReadingSave(propSessionId, expectedDocumentId)
      if (
        !saveResult.ok
        || !mountedRef.current
        || latestSessionIdRef.current !== propSessionId
        || activeDocumentIdRef.current !== expectedDocumentId
        || documentUnloadInFlightRef.current
        || documentMutationEpochRef.current !== expectedDocEpoch
        || isLoadingRef.current
        || resettingChatRouteRef.current
        || (canStartChatTurn && !canStartChatTurn())
      ) {
        return
      }

      setLimitNotices([])

      const turnId = buildTurnId()
      activeTurnIdRef.current = turnId
      rescuedTurnIdsRef.current.delete(turnId)
      assistantBuffersRef.current[turnId] = ''
      delete flowChatOutputsRef.current[turnId]

      const userMessage: Message = {
        role: 'user',
        content: submittedDraft,
        timestamp: new Date(),
        id: buildUserTurnMessageId(turnId),
        turnId,
      }

      setMessages(prev => [...prev, userMessage])
      setInputMessage(prev => (prev === submittedDraft ? '' : prev))

      try {
        // Use hook's sendMessage function
        await sendMessage(submittedDraft, propSessionId, { turnId })
        setRefinePrompt(null)
        setRefineText('')
      } catch (err) {
        console.error('Error sending message:', err)
        delete assistantBuffersRef.current[turnId]
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null
        }
        setMessages(prev => upsertAssistantTurnMessage(prev, {
          turnId,
          content: 'Sorry, I encountered an error. Please try again.',
          timestamp: new Date(),
          terminalState: 'turn_failed',
          terminalMessage: 'Sorry, I encountered an error. Please try again.',
          rescueState: null,
        }))
      } finally {
        clearProgressState()
      }
    } finally {
      pendingSubmissionRef.current = false
    }
  }

  const handleSendQuickMessage = async (text: string): Promise<boolean> => {
    if (!text.trim()) return false
    if (
      isLoadingRef.current
      || pendingSubmissionRef.current
      || resettingChatRouteRef.current
      || isReadingSendBlocked
      || documentUnloadInFlightRef.current
      || (canStartChatTurn && !canStartChatTurn())
    ) {
      return false
    }
    if (!propSessionId) {
      console.error('No session ID available')
      return false
    }

    pendingSubmissionRef.current = true
    const expectedDocumentId = activeDocumentIdRef.current
    const expectedDocEpoch = documentMutationEpochRef.current
    try {
      const saveResult = await waitForReadingSave(propSessionId, expectedDocumentId)
      if (
        !saveResult.ok
        || !mountedRef.current
        || latestSessionIdRef.current !== propSessionId
        || activeDocumentIdRef.current !== expectedDocumentId
        || documentUnloadInFlightRef.current
        || documentMutationEpochRef.current !== expectedDocEpoch
        || isLoadingRef.current
        || resettingChatRouteRef.current
        || (canStartChatTurn && !canStartChatTurn())
      ) {
        return false
      }

      setLimitNotices([])
      const turnId = buildTurnId()
      activeTurnIdRef.current = turnId
      rescuedTurnIdsRef.current.delete(turnId)
      assistantBuffersRef.current[turnId] = ''
      delete flowChatOutputsRef.current[turnId]

      const userMessage: Message = {
        role: 'user',
        content: text,
        timestamp: new Date(),
        id: buildUserTurnMessageId(turnId),
        turnId,
      }

      setMessages(prev => [...prev, userMessage])

      try {
        await sendMessage(text, propSessionId, { turnId })
        setRefinePrompt(null)
      } catch (err) {
        console.error('Error sending quick message:', err)
        delete assistantBuffersRef.current[turnId]
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null
        }
        setMessages(prev => upsertAssistantTurnMessage(prev, {
          turnId,
          content: 'Sorry, I encountered an error. Please try again.',
          timestamp: new Date(),
          terminalState: 'turn_failed',
          terminalMessage: 'Sorry, I encountered an error. Please try again.',
          rescueState: null,
        }))
      } finally {
        clearProgressState()
      }
      return true
    } finally {
      pendingSubmissionRef.current = false
    }
  }

  const handleKeyPress = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSendMessage()
    }
  }

  const handleInputChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const value = e.target.value
    setInputMessage(value)

    // Auto-resize the textarea to fit content up to the max-height
    if (textareaRef.current) {
      const el = textareaRef.current
      el.style.height = 'auto'
      const maxHeight = 120 // match CSS max-height
      const nextHeight = Math.min(el.scrollHeight, maxHeight)
      el.style.height = `${nextHeight}px`
      el.style.overflowY = el.scrollHeight > maxHeight ? 'auto' : 'hidden'
    }
  }

  const handleRefineSubmit = async () => {
    const submittedRefineText = refineText
    if (!submittedRefineText.trim()) return
    const sent = await handleSendQuickMessage(submittedRefineText)
    if (sent) {
      setRefineText(prev => (prev === submittedRefineText ? '' : prev))
    }
  }

  const hasUnsupportedEvidenceMessages = messages.some(
    (message) =>
      message.role === 'assistant'
      && (message.evidenceRecords?.length ?? 0) > 0
      && message.evidenceCurationSupported === false,
  )
  const unsupportedOnlyPrep =
    prepPreview !== null
    && !prepPreview.ready
    && hasUnsupportedEvidenceMessages
    && prepPreview.preparable_candidate_count === 0
    && prepPreview.extraction_result_count === 0
  const effectivePrepPreview = prepPreview
    ? {
        ...prepPreview,
        summary_text: unsupportedOnlyPrep
          ? UNSUPPORTED_CURATION_REVIEW_MESSAGE
          : prepPreview.summary_text,
        blocking_reasons: unsupportedOnlyPrep
          ? [UNSUPPORTED_CURATION_REVIEW_MESSAGE]
          : prepPreview.blocking_reasons,
        pending_supplements:
          activeDocumentId
          && prepPreviewBaselineRef.current?.documentId === activeDocumentId
          && (!prepPreview.document_id || prepPreview.document_id === activeDocumentId)
          && !paperFiles.isLoading
          && paperFiles.hasFreshData
          && paperFiles.networkFetchSeq > prepPreviewBaselineRef.current.networkFetchSeq
            ? paperFiles.pendingSupplements
            : (prepPreview.pending_supplements ?? []),
      }
    : null
  const prepSupplementalNotice = prepPreview?.ready && hasUnsupportedEvidenceMessages
    ? MIXED_CURATION_PREP_WARNING_MESSAGE
    : null

  const prepButtonLabel = isPreparingCuration
    ? 'Preparing...'
    : isLoadingPrepPreview
      ? 'Loading Scope...'
      : 'Prepare for Curation'

  const prepButtonDisabled = isLoadingPrepPreview || isPreparingCuration || !propSessionId

  const visibleConversationMessageCount = messages.length > 0
    ? messages.filter(
        (message) =>
          (message.role === 'user' || message.role === 'assistant')
          && message.type !== 'reading_changed',
      ).length
    : null

  const handleReviewAndCurateOpened = useCallback((messageId: string, sessionId: string) => {
    setMessages(prev => withUpdatedReviewAndCurateSessionId(prev, messageId, sessionId))
  }, [])

  const handleUnsupportedEvidenceReview = useCallback(() => {
    emitGlobalToast({
      message: UNSUPPORTED_CURATION_REVIEW_MESSAGE,
      severity: 'warning',
    })
  }, [])

  const handleDismissRefinePrompt = useCallback(() => {
    setRefinePrompt(null)
  }, [])

  useEffect(() => {
    const handleChatRunTerminal = (event: Event) => {
      const detail = (event as CustomEvent<ChatRunTerminalEventDetail>).detail
      if (detail?.runKind !== 'flow') {
        return
      }
      const terminalSessionId = normalizeOptionalText(detail.sessionId)
      if (terminalSessionId && terminalSessionId === normalizedSessionId) {
        setLiveExplicitFlowSessionId(terminalSessionId)
      }
    }

    window.addEventListener(CHAT_RUN_TERMINAL_EVENT, handleChatRunTerminal)
    return () => {
      window.removeEventListener(CHAT_RUN_TERMINAL_EVENT, handleChatRunTerminal)
    }
  }, [normalizedSessionId])

  useEffect(() => {
    if (!normalizedSessionId) {
      return
    }
    const sawStoppedExplicitFlow = events.some((event) => {
      if (event.type !== 'STOP_CONFIRMED') {
        return false
      }
      const details = event.details as { run_kind?: unknown; server_accepted?: unknown } | undefined
      if (details?.run_kind !== 'flow' || details?.server_accepted !== true) {
        return false
      }
      const eventSessionId = getStreamEventSessionId(event as ChatStreamEvent)
      return !eventSessionId || eventSessionId === normalizedSessionId
    })
    if (sawStoppedExplicitFlow) {
      setLiveExplicitFlowSessionId(normalizedSessionId)
    }
  }, [events, normalizedSessionId])

  const hasExplicitFlowRunInSession = useMemo(
    () => (
      Boolean(normalizedSessionId && liveExplicitFlowSessionId === normalizedSessionId)
      || messages.some((message) => message.isExplicitFlowSummary === true)
    ),
    [liveExplicitFlowSessionId, messages, normalizedSessionId],
  )

  const loadChatRoutePreference = useCallback(async () => {
    if (!storageUserId) {
      chatRouteLoadRequestSeqRef.current += 1
      setChatRouteStateUserId(null)
      setChatRoutePreference(null)
      setChatRouteLoadError(null)
      return
    }

    const requestSeq = chatRouteLoadRequestSeqRef.current + 1
    chatRouteLoadRequestSeqRef.current = requestSeq
    const requestVersion = getChatRoutePreferenceVersion(storageUserId)
    const requestAuthGeneration = getChatRoutePreferenceAuthGeneration()
    setChatRouteStateUserId(storageUserId)
    setChatRouteLoadError(null)

    try {
      const result = await fetchChatRoutePreference(storageUserId)
      if (
        !mountedRef.current
        || chatRouteLoadRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceVersion(storageUserId) !== requestVersion
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      if (
        result
        && (result.mode === 'automatic' || result.mode === 'agent' || result.mode === 'flow')
      ) {
        setChatRouteStateUserId(storageUserId)
        setChatRoutePreference(result)
      }
      setChatRouteLoadError(null)
    } catch {
      if (
        !mountedRef.current
        || chatRouteLoadRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceVersion(storageUserId) !== requestVersion
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      setChatRouteStateUserId(storageUserId)
      setChatRouteLoadError(
        'Could not check your chat default. Retry to see whether a saved agent or flow is active.',
      )
    }
  }, [storageUserId])

  useEffect(() => {
    if (!storageUserId) {
      return undefined
    }
    return subscribeChatRoutePreference(storageUserId, (nextPreference) => {
      setChatRouteStateUserId(storageUserId)
      setChatRoutePreference(nextPreference)
      setChatRouteLoadError(null)
    })
  }, [storageUserId])

  useEffect(() => {
    chatRouteResetRequestSeqRef.current += 1
    resettingChatRouteRef.current = false
    setIsResettingChatRoute(false)
    setChatRouteStateUserId(storageUserId)
    setChatRoutePreference(null)
    setChatRouteLoadError(null)
    void loadChatRoutePreference()
  }, [loadChatRoutePreference, storageUserId])

  const handleRetryChatRouteLoad = useCallback(() => {
    void loadChatRoutePreference()
  }, [loadChatRoutePreference])

  const handleResetChatRoutePreference = useCallback(async () => {
    if (!storageUserId || resettingChatRouteRef.current) {
      return
    }
    const requestSeq = chatRouteResetRequestSeqRef.current + 1
    chatRouteResetRequestSeqRef.current = requestSeq
    const requestAuthGeneration = getChatRoutePreferenceAuthGeneration()
    resettingChatRouteRef.current = true
    setIsResettingChatRoute(true)
    try {
      const result = await clearChatRoutePreference(storageUserId)
      if (
        !mountedRef.current
        || chatRouteResetRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      setChatRouteStateUserId(storageUserId)
      setChatRoutePreference(result)
      setChatRouteLoadError(null)
    } catch (error) {
      if (
        !mountedRef.current
        || chatRouteResetRequestSeqRef.current !== requestSeq
        || getChatRoutePreferenceAuthGeneration() !== requestAuthGeneration
      ) {
        return
      }
      emitGlobalToast({
        message: error instanceof Error
          ? error.message
          : "We couldn't clear your chat default.",
        severity: 'error',
      })
    } finally {
      if (mountedRef.current && chatRouteResetRequestSeqRef.current === requestSeq) {
        resettingChatRouteRef.current = false
        setIsResettingChatRoute(false)
      }
    }
  }, [storageUserId])

  const scopedChatRoutePreference = chatRouteStateUserId === storageUserId ? chatRoutePreference : null
  const scopedChatRouteLoadError = chatRouteStateUserId === storageUserId ? chatRouteLoadError : null
  const scopedIsResettingChatRoute = chatRouteStateUserId === storageUserId ? isResettingChatRoute : false

  return {
    activeDocument,
    chatRouteLoadError: scopedChatRouteLoadError,
    chatRoutePreference: scopedChatRoutePreference,
    conversationStatus,
    effectivePrepPreview,
    feedbackDialogOpen,
    feedbackMessageData,
    feedbackSessionId,
    flowProgress,
    hasExplicitFlowRunInSession,
    headerReadingControl,
    inputMessage,
    isLoading,
    isLoadingPrepPreview,
    isPreparingCuration,
    isReadingSelectionEmpty,
    isReadingSendBlocked,
    isResetting,
    isResettingChatRoute: scopedIsResettingChatRoute,
    isUnloadingPDF,
    limitNotices,
    messages,
    messagesContainerRef,
    normalizedSessionId,
    prepButtonDisabled,
    prepButtonLabel,
    prepDialogError,
    prepDialogOpen,
    prepStatus,
    prepSupplementalNotice,
    progressMessage,
    propSessionId,
    readingFilesError,
    refinePrompt,
    refineText,
    sessionIdCopied,
    textareaRef,
    user,
    visibleConversationMessageCount,
    weaviateConnected,
    showCurationDbWarning,
    handleClosePrepDialog,
    handleConfirmPrep,
    handleCopyMessage,
    handleCopySessionId,
    handleDismissRefinePrompt,
    handleFeedbackClick,
    handleFeedbackDialogClose,
    handleFeedbackSubmit,
    handleInputChange,
    handleKeyPress,
    handleOpenCurationWorkspace,
    handleOpenPrepDialog,
    handleRefreshPrepPreview,
    handleRefineSubmit,
    handleResetChatRoutePreference,
    handleResetConversation,
    handleRetryChatRouteLoad,
    handleReviewAndCurateOpened,
    handleSendMessage,
    handleSendQuickMessage,
    handleUnloadPDF,
    handleUnsupportedEvidenceReview,
    setRefineText,
  }
}
