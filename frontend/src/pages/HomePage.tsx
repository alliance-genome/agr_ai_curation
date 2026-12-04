import { useState, useRef, useEffect, useCallback, useMemo } from 'react'
import { debug } from '@/utils/env'
import { Box, Backdrop, CircularProgress, Typography, Stack, Button, Alert } from '@mui/material'
import { alpha, styled } from '@mui/material/styles'
import { Panel, PanelGroup } from 'react-resizable-panels'
import WorkspaceResizeHandle from '@/components/WorkspaceResizeHandle'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'

import Chat from '@/components/Chat'
import type { RestoredChatTranscript } from '@/components/Chat/types'
import type {
  ChatReadingSummary,
  SessionReadingPreference,
} from '@/components/documents/FileReadingMenu'
import RightPanel from '@/components/RightPanel'
import { INITIAL_TABS } from '@/types/ComponentProps'
import { useAuth } from '@/contexts/AuthContext'
import { type SendChatMessageOptions, useChatStream } from '@/hooks/useChatStream'
import {
  getChatLocalStorageKeys,
  pruneChatMessageCacheMessages,
} from '@/lib/chatCacheKeys'
import {
  safeGetItem,
  safeRemoveItem,
  safeSetItem,
  safeSetJson,
} from '@/lib/browserStorage'
import { normalizeChatHistoryValue } from '@/lib/chatHistoryNormalization'
import { LatestIntent, type LatestIntentOperation } from '@/lib/latestIntent'
import {
  beginChatDocumentIntent,
  type ChatDocumentContext,
  invalidateChatDocumentIntent,
} from '@/features/documents/chatDocumentIntent'
import {
  HOME_PDF_VIEWER_OWNER,
} from '@/components/pdfViewer/pdfEvents'
import {
  rehydrateChatDocumentFromSource,
} from '@/features/documents/chatDocumentRehydration'
import {
  DOCUMENT_LOADING_STORAGE_KEY,
  DOCUMENT_LOAD_COMPLETE_EVENT,
  DOCUMENT_LOAD_ERROR_EVENT,
  DOCUMENT_LOAD_START_EVENT,
  failDocumentLoad,
  startDocumentLoad,
} from '@/features/documents/documentLoadEvents'
import {
  dispatchChatDocumentChanged,
  loadDocumentForChat,
} from '@/features/documents/pdfUploadFlow'
import { readCurationApiError } from '@/features/curation/services/api'
import { fetchChatHistoryTranscript } from '@/features/history/chatHistoryTranscript'
import {
  ASSISTANT_CHAT_HISTORY_KIND,
  buildRestorableChatMessages,
  type ChatHistoryActiveDocument,
  type RestorableChatMessage,
} from '@/services/chatHistoryApi'

const Root = styled(Box)(({ theme }) => ({
  flex: 1,
  display: 'flex',
  height: '100%',
  minHeight: 0,
  minWidth: 0,
  overflow: 'hidden',
  backgroundColor: theme.palette.background.default,
  color: theme.palette.text.primary,
}))

const PanelSection = styled(Box)(() => ({
  flex: 1,
  display: 'flex',
  flexDirection: 'column',
  minHeight: 0,
  minWidth: 0,
  height: '100%',
  paddingTop: 0,
  '& > *': {
    flex: 1,
    minHeight: 0,
    minWidth: 0,
    height: '100%',
  },
}))

const ResizeHandle = styled(WorkspaceResizeHandle)(({ theme }) => ({
  width: 4,
  flex: '0 0 4px',
  backgroundColor: theme.palette.divider,
  cursor: 'col-resize',
  transition: 'background-color 0.2s ease',
  borderRadius: theme.shape.borderRadius,
  position: 'relative',
  '&:hover, &[data-resize-handle-active]': {
    backgroundColor: theme.palette.primary.main,
  },
  '&::after': {
    content: '""',
    position: 'absolute',
    top: '50%',
    left: '50%',
    transform: 'translate(-50%, -50%)',
    width: 2,
    height: 32,
    borderRadius: 1,
    backgroundColor: alpha(theme.palette.text.primary, theme.palette.mode === 'dark' ? 0.45 : 0.36),
    pointerEvents: 'none',
  },
}))

const RIGHT_PANEL_TAB_KEY = 'home-right-panel-tab'

interface DurableChatSessionResponse {
  session_id: string
  created_at: string
  updated_at: string
  title?: string | null
  active_document_id?: string | null
  active_document?: ChatHistoryActiveDocument | null
  reading_customized?: boolean
  reading_document_id?: string | null
  reading_file_ids?: string[] | null
}

interface LoadForChatRouteDocument {
  id: string
  filename?: string | null
}

function readLoadForChatRouteDocument(state: unknown): LoadForChatRouteDocument | null {
  const maybeState = state as { loadForChatDocument?: unknown } | null
  const maybeDocument = maybeState?.loadForChatDocument as {
    id?: unknown
    filename?: unknown
  } | null

  if (!maybeDocument || typeof maybeDocument.id !== 'string' || !maybeDocument.id.trim()) {
    return null
  }

  return {
    id: maybeDocument.id,
    filename: typeof maybeDocument.filename === 'string' ? maybeDocument.filename : null,
  }
}

function HomePage() {
  const { user } = useAuth()
  const location = useLocation()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedSessionId = normalizeChatHistoryValue(searchParams.get('session'))
  const chatStorageKeys = useMemo(
    () => (user?.uid ? getChatLocalStorageKeys(user.uid) : null),
    [user?.uid],
  )

  // Manage session state at HomePage level for sharing between Chat and RightPanel
  const [sessionId, setSessionId] = useState<string | null>(null)
  const sessionIdRef = useRef<string | null>(null)
  const sessionInitPromiseRef = useRef<Promise<string> | null>(null)
  const latestCreatedSessionRef = useRef<DurableChatSessionResponse | null>(null)
  const handledRouteDocumentLoadRef = useRef<string | null>(null)
  const documentLoadingTimeoutIdRef = useRef<number | null>(null)
  const sessionIntentRef = useRef(new LatestIntent())
  const documentOperationRef = useRef<LatestIntentOperation | null>(null)
  const [isBootstrappingSession, setIsBootstrappingSession] = useState(true)
  const [missingSessionId, setMissingSessionId] = useState<string | null>(null)
  const [sessionBootstrapError, setSessionBootstrapError] = useState<string | null>(null)
  const [isStartingNewChat, setIsStartingNewChat] = useState(false)
  const [restoredTranscript, setRestoredTranscript] = useState<RestoredChatTranscript | null>(null)
  const [restoredSessionReading, setRestoredSessionReading] = useState<SessionReadingPreference | null>(null)
  const [chatReadingSummary, setChatReadingSummary] = useState<ChatReadingSummary | null>(null)

  const documentContextRef = useRef<ChatDocumentContext | null>(null)
  const chatReadingSummaryRef = useRef<ChatReadingSummary | null>(null)
  const currentUserIdRef = useRef(user?.uid)
  currentUserIdRef.current = user?.uid
  const handleDocumentContextChange = useCallback((context: ChatDocumentContext | null) => {
    documentContextRef.current = context
  }, [])
  const handleReadingSummaryChange = useCallback((summary: ChatReadingSummary | null) => {
    chatReadingSummaryRef.current = summary
    setChatReadingSummary(summary)
  }, [])

  // Document loading overlay state
  const [loadingDocument, setLoadingDocument] = useState(false)
  const [loadingError, setLoadingError] = useState<string | null>(null)

  const beginDocumentOperation = useCallback(() => {
    const operation = beginChatDocumentIntent()
    documentOperationRef.current = operation
    handleDocumentContextChange(null)
    return operation
  }, [handleDocumentContextChange])

  useEffect(() => () => {
    invalidateChatDocumentIntent(documentOperationRef.current)
    documentOperationRef.current = null
  }, [])

  // Right panel tab state (persisted)
  const [rightPanelTab, setRightPanelTab] = useState<number>(() => {
    if (searchParams.get('flow')) return INITIAL_TABS.findIndex((tab) => tab.id === 'tools')
    const stored = safeGetItem(() => window.localStorage, RIGHT_PANEL_TAB_KEY, {
      owner: 'preferences',
      key: RIGHT_PANEL_TAB_KEY,
      quiet: true,
    })
    if (!stored.ok) {
      return 0
    }
    return stored.value ? parseInt(stored.value, 10) : 0
  })

  // Persist tab changes
  const handleRightPanelTabChange = useCallback((tabIndex: number) => {
    setRightPanelTab(tabIndex)
    safeSetItem(() => window.localStorage, RIGHT_PANEL_TAB_KEY, String(tabIndex), {
      owner: 'preferences',
      key: RIGHT_PANEL_TAB_KEY,
    })
  }, [])

  // Single shared SSE stream for both Chat and AuditPanel
  const {
    events,
    eventStreamVersion,
    durableReconciliationVersion,
    processedEventCount,
    isLoading,
    sendMessage,
    markEventsProcessed,
    stopStream,
    executeFlow,
  } = useChatStream(sessionId)

  const isLoadingRef = useRef(isLoading)
  isLoadingRef.current = isLoading
  const activeTurnLauncherRef = useRef<'chat' | 'flow' | null>(null)
  const pendingFlowLaunchRef = useRef<{
    token: symbol
    canceled: boolean
    cancelWait: () => void
  } | null>(null)

  const canStartChatTurn = useCallback(
    () => (
      !isLoadingRef.current
      && activeTurnLauncherRef.current === null
      && pendingFlowLaunchRef.current === null
    ),
    [],
  )

  const handleChatSendMessage = useCallback(async (
    message: string,
    targetSessionId: string,
    options?: SendChatMessageOptions,
  ) => {
    if (
      isLoadingRef.current
      || activeTurnLauncherRef.current !== null
      || pendingFlowLaunchRef.current !== null
    ) {
      return
    }
    activeTurnLauncherRef.current = 'chat'
    try {
      await sendMessage(message, targetSessionId, options)
    } finally {
      if (activeTurnLauncherRef.current === 'chat') {
        activeTurnLauncherRef.current = null
      }
    }
  }, [sendMessage])

  const handleStopStream = useCallback(() => {
    let canceledPendingLaunch = false
    if (pendingFlowLaunchRef.current) {
      pendingFlowLaunchRef.current.canceled = true
      pendingFlowLaunchRef.current.cancelWait()
      pendingFlowLaunchRef.current = null
      canceledPendingLaunch = true
    }
    if (sessionIdRef.current && (!canceledPendingLaunch || isLoadingRef.current)) {
      void stopStream(sessionIdRef.current)
    }
  }, [stopStream])

  const clearDocumentLoadingTimeout = useCallback(() => {
    if (documentLoadingTimeoutIdRef.current === null) {
      return
    }

    window.clearTimeout(documentLoadingTimeoutIdRef.current)
    documentLoadingTimeoutIdRef.current = null
  }, [])

  const persistSessionId = useCallback((nextSessionId: string | null) => {
    sessionIdRef.current = nextSessionId
    setSessionId(nextSessionId)

    if (!nextSessionId) {
      latestCreatedSessionRef.current = null
    }

    if (chatStorageKeys) {
      if (nextSessionId) {
        safeSetItem(() => window.localStorage, chatStorageKeys.sessionId, nextSessionId, {
          owner: 'chat',
          workflowCritical: true,
        })
      } else {
        safeRemoveItem(() => window.localStorage, chatStorageKeys.sessionId, {
          owner: 'chat',
          workflowCritical: true,
        })
      }
    }

    sessionInitPromiseRef.current = nextSessionId ? Promise.resolve(nextSessionId) : null
  }, [chatStorageKeys])

  const clearPersistedMessages = useCallback(() => {
    if (!chatStorageKeys) {
      return
    }

    safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
      owner: 'chat',
      workflowCritical: true,
    })
  }, [chatStorageKeys])

  // Best-effort browser cache of the resumed transcript. Chat renders the
  // transcript from React state, so a failed write never hides it.
  const persistSessionMessages = useCallback((
    activeSessionId: string,
    messages: RestorableChatMessage[],
  ) => {
    if (!chatStorageKeys) {
      return
    }

    const prunedMessages = pruneChatMessageCacheMessages(messages)
    if (prunedMessages.length === 0) {
      safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
        owner: 'chat',
        workflowCritical: true,
      })
      return
    }

    safeSetJson(() => window.localStorage, chatStorageKeys.messages, {
      session_id: activeSessionId,
      messages: prunedMessages,
    }, {
      owner: 'chat',
      workflowCritical: true,
    })
  }, [chatStorageKeys])

  const clearDocumentContext = useCallback(async (operation?: LatestIntentOperation) => {
    if (operation && !operation.ownsLatest()) {
      return
    }
    safeRemoveItem(() => window.sessionStorage, DOCUMENT_LOADING_STORAGE_KEY, {
      owner: 'workflow',
      workflowCritical: true,
    })
    setLoadingDocument(false)

    if (chatStorageKeys) {
      safeRemoveItem(() => window.localStorage, chatStorageKeys.activeDocument, {
        owner: 'chat',
        workflowCritical: true,
      })
      safeRemoveItem(() => window.localStorage, chatStorageKeys.pdfViewerSession, {
        owner: 'pdf-viewer',
        workflowCritical: true,
      })
    }

    try {
      await fetch('/api/chat/document', {
        method: 'DELETE',
        credentials: 'include',
        signal: operation?.signal,
        headers: operation
          ? {
              'X-Chat-Document-Intent-Owner': operation.owner,
              'X-Chat-Document-Intent-Generation': String(operation.generation),
            }
          : undefined,
      })
    } catch (error) {
      console.warn('Failed to clear chat document context', error)
    }

    if (operation && !operation.ownsLatest()) {
      return
    }

    window.dispatchEvent(new CustomEvent('chat-document-changed', {
      detail: {
        active: false,
        document: null,
        ownerToken: HOME_PDF_VIEWER_OWNER,
      },
    }))
  }, [chatStorageKeys])

  const rehydrateDocumentContext = useCallback(async (
    document: ChatHistoryActiveDocument | null | undefined,
    operation: LatestIntentOperation,
  ) => {
    if (!operation.ownsLatest()) {
      return
    }
    if (!document) {
      setLoadingDocument(false)
      setLoadingError(null)
      await clearDocumentContext(operation)
      return
    }

    try {
      setLoadingError(null)
      setLoadingDocument(true)
      startDocumentLoad({
        documentId: document.id,
        filename: document.filename,
        message: `Restoring ${document.filename ?? 'the active document'} for chat...`,
      })

      await rehydrateChatDocumentFromSource({
        loadDocument: async () => document,
        chatStorageKeys,
        ensureLoadedForChat: true,
        ownerToken: HOME_PDF_VIEWER_OWNER,
        operation,
      })
    } catch (error) {
      if (!operation.ownsLatest()) {
        return
      }
      console.error('Failed to restore document context for resumed chat', error)
      failDocumentLoad({
        documentId: document.id,
        filename: document.filename,
        message: `Unable to restore ${document.filename ?? 'the active document'} for this chat session.`,
      })
      setLoadingDocument(false)
      setLoadingError(
        `Unable to restore ${document.filename ?? 'the active document'} for this chat session.`,
      )
      await clearDocumentContext(operation)
    }
  }, [chatStorageKeys, clearDocumentContext])

  // Create new session via backend API
  const createSession = useCallback(async (): Promise<DurableChatSessionResponse> => {
    const response = await fetch('/api/chat/session', {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        chat_kind: ASSISTANT_CHAT_HISTORY_KIND,
      }),
    })

    if (!response.ok) {
      throw new Error(await readCurationApiError(response))
    }

    const data = await response.json() as DurableChatSessionResponse
    const nextSessionId = normalizeChatHistoryValue(data.session_id)
    if (!nextSessionId) {
      throw new Error('Chat session response did not include a session ID')
    }

    const normalizedSession = {
      ...data,
      session_id: nextSessionId,
    }
    return normalizedSession
  }, [])

  // Ensure session exists before operations
  const ensureSession = useCallback(async (
    operation?: LatestIntentOperation,
  ): Promise<string> => {
    // Check ref first (in-memory)
    if (sessionIdRef.current) {
      return sessionIdRef.current
    }

    // Check localStorage (persisted from previous navigation)
    const storedSession = chatStorageKeys
      ? safeGetItem(() => window.localStorage, chatStorageKeys.sessionId, {
          owner: 'chat',
          workflowCritical: true,
        })
      : null
    const storedSessionId = storedSession?.ok
      ? normalizeChatHistoryValue(storedSession.value)
      : null
    if (storedSessionId) {
      persistSessionId(storedSessionId)
      return storedSessionId
    }

    // No existing session - create new one
    if (!sessionInitPromiseRef.current) {
      sessionInitPromiseRef.current = createSession()
        .then((session) => {
          latestCreatedSessionRef.current = session
          return session.session_id
        })
        .catch((error) => {
          sessionInitPromiseRef.current = null
          throw error
        })
    }

    const activeSessionId = await sessionInitPromiseRef.current
    if (operation && !operation.ownsLatest()) {
      throw new DOMException('Session initialization superseded', 'AbortError')
    }
    persistSessionId(activeSessionId)
    clearPersistedMessages()
    return activeSessionId
  }, [chatStorageKeys, clearPersistedMessages, createSession, persistSessionId])

  // Read the committed Chat selection, never the PDF viewer's restoration cache.
  // Recheck after awaiting the session: a load/unload/navigation can supersede it.
  const handleExecuteFlow = useCallback(async (flowId: string) => {
    if (isLoadingRef.current || activeTurnLauncherRef.current !== null || pendingFlowLaunchRef.current !== null) {
      throw new Error('A chat turn or flow is already running.')
    }
    const selection = documentContextRef.current
    const isCurrent = () => Boolean(
      selection
      && selection === documentContextRef.current
      && selection.userId === currentUserIdRef.current
      && selection.sessionId === sessionIdRef.current
      && selection.operation.ownsLatest(),
    )
    const requireCurrent = () => {
      if (!isCurrent()) throw new Error(
        'Document selection is not ready. Wait for the paper to finish loading, or load it again from Documents.',
      )
      if (chatReadingSummaryRef.current?.isEmptySelection) throw new Error(
        'Select at least one file in Reading to run a flow.',
      )
      if (chatReadingSummaryRef.current?.filesError) throw new Error(
        chatReadingSummaryRef.current.filesError,
      )
    }
    requireCurrent()

    let resolveCancel!: () => void
    const cancelPromise = new Promise<'canceled'>((resolve) => {
      resolveCancel = () => resolve('canceled')
    })
    const launchToken = {
      token: Symbol('flow-launch'),
      canceled: false,
      cancelWait: resolveCancel,
    }
    pendingFlowLaunchRef.current = launchToken

    try {
      const currentSessionId = await ensureSession()
      if (launchToken.canceled || pendingFlowLaunchRef.current !== launchToken) {
        return
      }
      requireCurrent()
      const waitForPendingSave = chatReadingSummaryRef.current?.waitForPendingSave
      if (waitForPendingSave) {
        const raceResult = await Promise.race([
          waitForPendingSave(currentSessionId, selection!.documentId ?? null),
          cancelPromise,
        ])
        if (raceResult === 'canceled' || launchToken.canceled || pendingFlowLaunchRef.current !== launchToken) {
          return
        }
        requireCurrent()
        if (!raceResult.ok) {
          throw new Error(raceResult.error || 'Failed to save Reading file selection.')
        }
      }
      if (isLoadingRef.current || activeTurnLauncherRef.current !== null) {
        throw new Error('A chat turn is already running.')
      }
      activeTurnLauncherRef.current = 'flow'
      try {
        await executeFlow(flowId, currentSessionId, selection!.documentId)
      } finally {
        if (activeTurnLauncherRef.current === 'flow') {
          activeTurnLauncherRef.current = null
        }
      }
    } finally {
      if (pendingFlowLaunchRef.current === launchToken) {
        pendingFlowLaunchRef.current = null
      }
    }
  }, [ensureSession, executeFlow])

  useEffect(() => {
    if (!user?.uid) {
      return
    }

    const operation = sessionIntentRef.current.begin()
    const documentOperation = beginDocumentOperation()

    const bootstrapSession = async () => {
      let restoringStoredSession: string | null = null
      setIsBootstrappingSession(true)
      setMissingSessionId(null)
      setSessionBootstrapError(null)
      setRestoredTranscript(null)
      setRestoredSessionReading(null)

      try {
        const storedSession = !requestedSessionId && chatStorageKeys
          ? safeGetItem(() => window.localStorage, chatStorageKeys.sessionId, {
              owner: 'chat',
              workflowCritical: true,
            })
          : null
        restoringStoredSession = storedSession?.ok
          ? normalizeChatHistoryValue(storedSession.value)
          : null
        const restoreSessionId = requestedSessionId ?? restoringStoredSession

        // Every known session renders its full server transcript; the browser
        // cache holds only recent messages and is never the source of truth.
        if (restoreSessionId) {
          const detail = await fetchChatHistoryTranscript({
            sessionId: restoreSessionId,
            chatKind: ASSISTANT_CHAT_HISTORY_KIND,
            signal: operation.signal,
          })

          if (!operation.ownsLatest()) {
            return
          }

          const activeSessionId =
            normalizeChatHistoryValue(detail.session.session_id) ?? restoreSessionId
          const restoredMessages = buildRestorableChatMessages(detail.messages)
          persistSessionId(activeSessionId)
          setRestoredTranscript({ sessionId: activeSessionId, messages: restoredMessages })
          setRestoredSessionReading({
            sessionId: activeSessionId,
            boundDocumentId: detail.session.active_document_id ?? null,
            customized: Boolean(detail.session.reading_customized),
            documentId: detail.session.reading_document_id ?? null,
            fileIds: detail.session.reading_file_ids ?? null,
          })
          persistSessionMessages(activeSessionId, restoredMessages)
          // A stored session keeps its current document context; only an
          // explicit resume switches the chat to the session's document.
          if (requestedSessionId) {
            await rehydrateDocumentContext(detail.active_document, documentOperation)
          }

          if (operation.ownsLatest()) {
            setIsBootstrappingSession(false)
          }
          return
        }

        const activeSessionId = await ensureSession(operation)
        if (!operation.ownsLatest()) {
          return
        }

        const createdSession = latestCreatedSessionRef.current?.session_id === activeSessionId
          ? latestCreatedSessionRef.current
          : null
        setRestoredSessionReading({
          sessionId: activeSessionId,
          boundDocumentId: createdSession?.active_document_id ?? null,
          customized: Boolean(createdSession?.reading_customized),
          documentId: createdSession?.reading_document_id ?? null,
          fileIds: createdSession?.reading_file_ids ?? null,
        })
        await rehydrateDocumentContext(
          createdSession ? createdSession.active_document : null,
          documentOperation,
        )

        if (operation.ownsLatest()) {
          setIsBootstrappingSession(false)
        }
      } catch (error) {
        if (!operation.ownsLatest()) {
          return
        }

        const errorMessage = error instanceof Error
          ? error.message
          : 'Unable to initialize the durable chat session.'
        const failedSessionId = requestedSessionId ?? restoringStoredSession
        const sessionNotFound = Boolean(failedSessionId)
          && errorMessage.toLowerCase().includes('not found')

        // A transient failure restoring the stored session keeps it, so a
        // reload retries the same chat instead of starting a new one.
        if (!restoringStoredSession || sessionNotFound) {
          persistSessionId(null)
          clearPersistedMessages()
          await clearDocumentContext(documentOperation)

          if (!operation.ownsLatest()) {
            return
          }
        }

        if (failedSessionId && sessionNotFound) {
          setMissingSessionId(failedSessionId)
          setSessionBootstrapError(null)
        } else {
          setMissingSessionId(null)
          setSessionBootstrapError(errorMessage)
        }

        setIsBootstrappingSession(false)
      }
    }

    void bootstrapSession()

    return () => {
      if (operation.ownsLatest()) {
        sessionIntentRef.current.invalidate()
      }
      invalidateChatDocumentIntent(documentOperation)
    }
  }, [
    chatStorageKeys,
    beginDocumentOperation,
    clearDocumentContext,
    clearPersistedMessages,
    ensureSession,
    persistSessionId,
    persistSessionMessages,
    requestedSessionId,
    rehydrateDocumentContext,
    user?.uid,
  ])

  // Keep ref in sync with state
  useEffect(() => {
    sessionIdRef.current = sessionId
  }, [sessionId])

  useEffect(() => {
    if (isBootstrappingSession || !user?.uid) {
      return
    }

    const routeDocument = readLoadForChatRouteDocument(location.state)
    if (!routeDocument) {
      return
    }

    const routeLoadKey = routeDocument.id
    if (handledRouteDocumentLoadRef.current === routeLoadKey) {
      return
    }
    handledRouteDocumentLoadRef.current = routeLoadKey
    const operation = beginDocumentOperation()

    navigate(
      {
        pathname: location.pathname,
        search: location.search,
        hash: location.hash,
      },
      { replace: true, state: null },
    )

    const loadRouteDocument = async () => {
      startDocumentLoad({
        documentId: routeDocument.id,
        filename: routeDocument.filename,
        message: `Loading ${routeDocument.filename ?? 'document'} for chat...`,
      })
      setLoadingDocument(true)
      setLoadingError(null)

      try {
        const payload = await loadDocumentForChat(routeDocument.id, {
          signal: operation.signal,
          intentOwner: operation.owner,
          intentGeneration: operation.generation,
        })
        if (handledRouteDocumentLoadRef.current !== routeLoadKey || !operation.ownsLatest()) {
          return
        }
        window.setTimeout(() => {
          if (handledRouteDocumentLoadRef.current === routeLoadKey && operation.ownsLatest()) {
            dispatchChatDocumentChanged(payload)
          }
        }, 0)
      } catch (error) {
        if (handledRouteDocumentLoadRef.current !== routeLoadKey || !operation.ownsLatest()) {
          return
        }
        const message = error instanceof Error
          ? error.message
          : `Failed to load ${routeDocument.filename ?? 'the document'} for chat.`
        failDocumentLoad({
          documentId: routeDocument.id,
          filename: routeDocument.filename,
          message,
        })
        setLoadingDocument(true)
        setLoadingError(message)
      }
    }

    void loadRouteDocument()
  }, [
    isBootstrappingSession,
    beginDocumentOperation,
    location.hash,
    location.pathname,
    location.search,
    location.state,
    navigate,
    user?.uid,
  ])

  // Handle document loading overlay with timeout safety net
  useEffect(() => {
    // Check if we're in the middle of loading a document (e.g., after navigation)
    const loadingMarker = safeGetItem(() => window.sessionStorage, DOCUMENT_LOADING_STORAGE_KEY, {
      owner: 'workflow',
      workflowCritical: true,
    })
    if (loadingMarker.ok && loadingMarker.value === 'true') {
      setLoadingDocument(true)
    }

    const handleLoadStart = () => {
      debug.log('[HomePage] Document load started')
      handleDocumentContextChange(null)
      setLoadingDocument(true)
      setLoadingError(null)
    }

    const handleLoadComplete = () => {
      debug.log('[HomePage] Document load complete')
      clearDocumentLoadingTimeout()
      setLoadingDocument(false)
      setLoadingError(null)
    }

    const handleLoadError = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail
      const message = detail?.message ?? 'Paper loaded for chat, but the viewer could not show it.'
      debug.log('[HomePage] Document load error', message)
      clearDocumentLoadingTimeout()
      setLoadingDocument(true)
      setLoadingError(message)
    }

    window.addEventListener(DOCUMENT_LOAD_START_EVENT, handleLoadStart)
    window.addEventListener(DOCUMENT_LOAD_COMPLETE_EVENT, handleLoadComplete)
    window.addEventListener(DOCUMENT_LOAD_ERROR_EVENT, handleLoadError)

    return () => {
      window.removeEventListener(DOCUMENT_LOAD_START_EVENT, handleLoadStart)
      window.removeEventListener(DOCUMENT_LOAD_COMPLETE_EVENT, handleLoadComplete)
      window.removeEventListener(DOCUMENT_LOAD_ERROR_EVENT, handleLoadError)
    }
  }, [clearDocumentLoadingTimeout, handleDocumentContextChange])

  // Timeout safety net: if loading takes too long, show an error
  useEffect(() => {
    if (!loadingDocument || loadingError) {
      clearDocumentLoadingTimeout()
      return
    }

    const timeoutId = window.setTimeout(() => {
      const message = 'Document loading timed out before the chat handoff completed. The paper may still be processing, unavailable, or too large.'
      debug.log('[HomePage] Document loading timeout - showing error')
      failDocumentLoad({ message })
    }, 30000) // 30 second timeout
    documentLoadingTimeoutIdRef.current = timeoutId

    return () => {
      if (documentLoadingTimeoutIdRef.current === timeoutId) {
        documentLoadingTimeoutIdRef.current = null
      }
      window.clearTimeout(timeoutId)
    }
  }, [clearDocumentLoadingTimeout, loadingDocument, loadingError])

  // Dismiss loading overlay and clear error state
  const handleDismissLoading = useCallback(() => {
    clearDocumentLoadingTimeout()
    setLoadingDocument(false)
    setLoadingError(null)
    safeRemoveItem(() => window.sessionStorage, DOCUMENT_LOADING_STORAGE_KEY, {
      owner: 'workflow',
      workflowCritical: true,
    })
  }, [clearDocumentLoadingTimeout])

  const handleStartNewChat = useCallback(async () => {
    const operation = sessionIntentRef.current.begin()
    const documentOperation = beginDocumentOperation()
    setIsBootstrappingSession(true)
    setIsStartingNewChat(true)
    setMissingSessionId(null)
    setSessionBootstrapError(null)
    setLoadingError(null)
    setRestoredTranscript(null)
    setRestoredSessionReading(null)

    try {
      const createdSession = await createSession()
      if (!operation.ownsLatest()) {
        return
      }
      persistSessionId(createdSession.session_id)
      clearPersistedMessages()
      latestCreatedSessionRef.current = createdSession
      setRestoredSessionReading({
        sessionId: createdSession.session_id,
        boundDocumentId: createdSession.active_document_id ?? null,
        customized: Boolean(createdSession.reading_customized),
        documentId: createdSession.reading_document_id ?? null,
        fileIds: createdSession.reading_file_ids ?? null,
      })
      await rehydrateDocumentContext(createdSession.active_document, documentOperation)

      if (!operation.ownsLatest()) {
        return
      }

      const nextSearchParams = new URLSearchParams(searchParams)
      nextSearchParams.delete('session')
      setSearchParams(nextSearchParams, { replace: true })
      setIsBootstrappingSession(false)
    } catch (error) {
      if (!operation.ownsLatest()) {
        return
      }
      setSessionBootstrapError(
        error instanceof Error
          ? error.message
          : 'Unable to start a new durable chat session.',
      )
      setIsBootstrappingSession(false)
    } finally {
      if (operation.ownsLatest()) {
        setIsStartingNewChat(false)
      }
    }
  }, [beginDocumentOperation, clearPersistedMessages, createSession, persistSessionId, rehydrateDocumentContext, searchParams, setSearchParams])

  // Handle session changes from child components (e.g., Chat reset)
  const handleSessionChange = useCallback((newSessionId: string) => {
    debug.log('🔄 [HomePage] Session ID changed:', newSessionId)
    persistSessionId(newSessionId)
    setRestoredSessionReading({
      sessionId: newSessionId,
      boundDocumentId: null,
      customized: false,
      documentId: null,
      fileIds: null,
    })
    if (chatStorageKeys) {
      safeRemoveItem(() => window.localStorage, chatStorageKeys.messages, {
        owner: 'chat',
        workflowCritical: true,
      })
    }
  }, [chatStorageKeys, persistSessionId])

  if (isBootstrappingSession || !user?.uid) {
    return (
      <Root>
        <Stack
          spacing={2}
          sx={{
            alignItems: "center",
            justifyContent: "center",
            flex: 1
          }}>
          <CircularProgress />
          <Typography variant="h6">
            {requestedSessionId ? 'Restoring chat session...' : 'Preparing chat session...'}
          </Typography>
        </Stack>
      </Root>
    );
  }

  if (missingSessionId || sessionBootstrapError) {
    return (
      <Root>
        <Stack
          spacing={2}
          sx={{
            alignItems: "center",
            justifyContent: "center",
            flex: 1,
            px: 3,
            py: 4,
            maxWidth: 720,
            mx: 'auto'
          }}>
          <Alert severity={missingSessionId ? 'warning' : 'error'} sx={{ width: '100%' }}>
            {missingSessionId
              ? 'This chat session is unavailable. It may have been deleted.'
              : sessionBootstrapError}
          </Alert>
          <Button
            variant="contained"
            onClick={handleStartNewChat}
            disabled={isStartingNewChat}
          >
            {isStartingNewChat ? 'Starting...' : 'Start new chat'}
          </Button>
        </Stack>
      </Root>
    );
  }

  return (
    <Root>
      <PanelGroup
        direction="horizontal"
        autoSaveId="home-content-panels"
        style={{ width: '100%', height: '100%', display: 'flex', overflow: 'hidden' }}
      >
        <Panel defaultSize={50} minSize={24} maxSize={76}>
          <Box
            sx={{
              height: '100%',
              flex: 1,
              minHeight: 0,
              minWidth: 0,
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <Chat
              sessionId={sessionId}
              onSessionChange={handleSessionChange}
              onDocumentContextChange={handleDocumentContextChange}
              restoredTranscript={restoredTranscript}
              restoredSessionReading={restoredSessionReading}
              onReadingSummaryChange={handleReadingSummaryChange}
              canStartChatTurn={canStartChatTurn}
              events={events}
              eventStreamVersion={eventStreamVersion}
              processedEventCount={processedEventCount}
              isLoading={isLoading}
              sendMessage={handleChatSendMessage}
              markEventsProcessed={markEventsProcessed}
            />
          </Box>
        </Panel>

        <ResizeHandle aria-label="Resize chat and Audit/Tools panels" />

        <Panel defaultSize={50} minSize={20} maxSize={58}>
          <PanelSection sx={{
            pl: 1,
            overflowX: 'auto',
            // Keep Audit/Tools usable when the PDF leaves little horizontal room.
            '& > *': { minWidth: '18rem' },
          }}>
            <RightPanel
              sessionId={sessionId}
              sseEvents={events}
              eventStreamVersion={eventStreamVersion}
              durableReconciliationVersion={durableReconciliationVersion}
              onStop={handleStopStream}
              isStreaming={isLoading}
              onExecuteFlow={handleExecuteFlow}
              readingSummary={chatReadingSummary}
              activeTabIndex={rightPanelTab}
              onTabChange={handleRightPanelTabChange}
            />
          </PanelSection>
        </Panel>
      </PanelGroup>

      {/* Loading overlay when loading a document */}
      <Backdrop
        sx={{
          color: (theme) => theme.palette.common.white,
          zIndex: (theme) => theme.zIndex.drawer + 1,
          backdropFilter: 'blur(4px)',
        }}
        open={loadingDocument}
      >
        <Stack
          spacing={2}
          sx={{
            alignItems: "center",
            maxWidth: 400
          }}>
          {loadingError ? (
            <>
              <Alert
                severity="error"
                sx={{
                  width: '100%',
                  '& .MuiAlert-message': { color: 'inherit' }
                }}
              >
                {loadingError}
              </Alert>
              <Button
                variant="contained"
                color="primary"
                onClick={handleDismissLoading}
                sx={{ mt: 1 }}
              >
                Dismiss
              </Button>
            </>
          ) : (
            <>
              <CircularProgress color="inherit" size={60} />
              <Typography variant="h6" sx={{
                color: "inherit"
              }}>
                Loading document...
              </Typography>
            </>
          )}
        </Stack>
      </Backdrop>
    </Root>
  );
}

export default HomePage
