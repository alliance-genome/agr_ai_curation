/**
 * AuditPanel Component
 *
 * Top-level audit panel component that displays real-time agent activity.
 * Manages event list, auto-scroll, copy, and clear functionality.
 */

import React, { useState, useEffect, useRef } from 'react'
import { Box, Button, Typography } from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'
import ContentCopyIcon from '@mui/icons-material/ContentCopy'
import ClearIcon from '@mui/icons-material/Clear'
import type { AuditEvent, AuditEventType } from '../types/AuditEvent'
import AuditEventItem from './AuditEventItem'
import { copyText } from './Chat/copyText'
import { formatAuditEvent, parseSSEEvent } from '../utils/auditHelpers'
import type { SSEEvent } from '../hooks/useChatStream'
import { useAuth } from '../contexts/AuthContext'
import {
  clearChatRenderCacheForSession,
  getChatRenderCacheKeys,
} from '../lib/chatCacheKeys'
import { safeGetJson, safeSetJson } from '../lib/browserStorage'
import { getStreamEventSessionId } from '../lib/streamEventSession'

/**
 * Props for the AuditPanel component
 */
export interface AuditPanelProps {
  /**
   * Current chat session ID.
   * Used to scope audit events and automatically clear the panel when the session changes.
   */
  sessionId: string | null

  /**
   * Shared SSE events from useChatStream hook (lifted to HomePage).
   * This is the live event stream that powers the audit panel. The panel filters
   * these events to show only audit-relevant event types (all 10 audit event types).
   * Tests should explicitly pass empty array [] to test with no events.
   */
  sseEvents: SSEEvent[]

  /**
   * Identity of the retained SSE event list. Ordinary turns and durable
   * reconciliation both replace this list.
   */
  eventStreamVersion: number

  /** Changes only when durable history replaces the current turn transcript. */
  durableReconciliationVersion: number

  /**
   * Optional initial events for testing purposes.
   * Allows tests to pre-populate the panel with events without going through SSE.
   */
  initialEvents?: AuditEvent[]

  /**
   * Callback when user clicks the clear button.
   * Parent component can use this to perform additional cleanup if needed.
   */
  onClear?: () => void

  /**
   * Optional className for custom styling of the root container.
   */
  className?: string

  /**
   * Optional stop handler to abort current run.
   */
  onStop?: () => void

  /**
   * Whether a run is currently streaming (disables stop when false).
   */
  isStreaming?: boolean
}

/**
 * Main audit panel component that displays real-time AI agent activity.
 *
 * The AuditPanel component provides curators with a comprehensive view of all agent
 * actions, including supervisor decisions, crew dispatches, database queries, API
 * calls, and LLM reasoning. It subscribes to a unified SSE event stream and displays
 * all 10 audit event types in chronological order.
 *
 * Key features:
 * - **Real-time updates**: Automatically processes incoming SSE events
 * - **Session scoping**: Events are filtered by session ID and cleared on session change
 * - **Auto-scroll**: Smoothly scrolls to bottom when new events arrive
 * - **Copy to clipboard**: Allows curators to copy all events as formatted text
 * - **Manual clear**: Provides a clear button to reset the panel
 * - **Query transparency**: Displays SQL queries and API parameters inline
 *
 * The panel scrolls its own events container (matching Chat's local container
 * scroll pattern) and matches the chat panel's styling with custom scrollbar,
 * button placement, and responsive layout.
 *
 * @component
 * @example
 * ```tsx
 * import { useState } from 'react'
 * import { useChatStream } from '../hooks/useChatStream'
 *
 * function HomePage() {
 *   // Session ID managed separately
 *   const [sessionId, setSessionId] = useState<string | null>(null)
 *
 *   // Shared SSE stream (events renamed to sseEvents when passing to AuditPanel)
 *   const {
 *     events,
 *     eventStreamVersion,
 *     durableReconciliationVersion,
 *   } = useChatStream()
 *
 *   return (
 *     <AuditPanel
 *       sessionId={sessionId}
 *       sseEvents={events}
 *       eventStreamVersion={eventStreamVersion}
 *       durableReconciliationVersion={durableReconciliationVersion}
 *       onClear={() => console.log('Panel cleared')}
 *     />
 *   )
 * }
 * ```
 */
// Helper to save audit events to localStorage
const saveAuditEventsToStorage = (
  userId: string | null | undefined,
  sessionId: string,
  events: AuditEvent[],
) => {
  if (!userId) {
    return
  }

  const { auditEvents } = getChatRenderCacheKeys(userId, sessionId)
  safeSetJson(() => window.localStorage, auditEvents, events, {
    owner: 'audit',
    workflowCritical: true,
  })
}

// Helper to load audit events from localStorage
const loadAuditEventsFromStorage = (
  userId: string | null | undefined,
  sessionId: string,
): AuditEvent[] => {
  if (!userId) {
    return []
  }

  const { auditEvents } = getChatRenderCacheKeys(userId, sessionId)
  const stored = safeGetJson<Array<Omit<AuditEvent, 'timestamp'> & { timestamp: string }>>(
    () => window.localStorage,
    auditEvents,
    {
      owner: 'audit',
      workflowCritical: true,
    },
  )
  if (stored.ok && stored.value) {
    return stored.value.map((event) => ({
      ...event,
      timestamp: new Date(event.timestamp),
    }))
  }
  return []
}

// Helper to clear audit events from localStorage
const clearAuditEventsFromStorage = (
  userId: string | null | undefined,
  sessionId: string,
) => {
  if (!userId) {
    return
  }

  clearChatRenderCacheForSession(userId, sessionId)
}

const AuditPanel: React.FC<AuditPanelProps> = ({
  sessionId,
  sseEvents,
  eventStreamVersion,
  durableReconciliationVersion,
  initialEvents = [],
  onClear,
  className,
  onStop,
  isStreaming = false
}) => {
  const theme = useTheme()
  const { user } = useAuth()
  const storageUserId = user?.uid ?? null

  // Initialize events from initialEvents prop or localStorage
  const [events, setEvents] = useState<AuditEvent[]>(() => {
    if (initialEvents.length > 0) {
      return initialEvents
    }
    if (sessionId) {
      return loadAuditEventsFromStorage(storageUserId, sessionId)
    }
    return []
  })
  const [copied, setCopied] = useState(false)
  const [prevSessionId, setPrevSessionId] = useState<string | null>(sessionId)
  const eventsContainerRef = useRef<HTMLDivElement>(null)
  const processedEventCountRef = useRef(0)
  const processedEventStreamVersionRef = useRef(eventStreamVersion)
  const processedDurableReconciliationVersionRef = useRef(durableReconciliationVersion)
  const copiedResetTimeoutRef = useRef<number | null>(null)

  /**
   * Filter function to identify audit event types
   * NOTE: AGENT_THINKING is excluded because it emits per-token events that
   * flood the panel with word-by-word reasoning. AGENT_GENERATING is kept
   * as it's emitted once per phase.
   */
  const isAuditEvent = (eventType: string): eventType is AuditEventType => {
    const auditEventTypes: AuditEventType[] = [
      'SUPERVISOR_START',
      'SUPERVISOR_DISPATCH',
      'CREW_START',
      'AGENT_COMPLETE',
      'AGENT_GENERATING',
      // 'AGENT_THINKING' - excluded: per-token events create noise (word-by-word reasoning)
      'TOOL_START',
      'TOOL_COMPLETE',
      'LLM_CALL',
      'SUPERVISOR_RESULT',
      'SUPERVISOR_COMPLETE',
      'SUPERVISOR_ERROR',
      'SPECIALIST_RETRY',
      'SPECIALIST_RETRY_SUCCESS',
      'SPECIALIST_ERROR',
      'FORMATTER_PROCESSING',
      'DOMAIN_PLAN_CREATED',
      'DOMAIN_PLANNING',
      'DOMAIN_EXECUTION_START',
      'DOMAIN_COMPLETED',
      'DOMAIN_CATEGORY_ERROR',
      'DOMAIN_SKIPPED',
      'DOMAIN_WARNING',
      'FLOW_STEP_EVIDENCE',
      'FLOW_STEP_TIMING',
      'FLOW_VALIDATION_GROUP_TIMING',
      'FILE_READY',
    ]
    return auditEventTypes.includes(eventType as AuditEventType)
  }

  // Load events from localStorage when sessionId changes
  useEffect(() => {
    if (sessionId !== prevSessionId) {
      // Try to load saved events for the new session
      if (sessionId) {
        const savedEvents = loadAuditEventsFromStorage(storageUserId, sessionId)
        setEvents(savedEvents)
      } else {
        setEvents([])
      }
      setPrevSessionId(sessionId)
      // Reset processed events tracker for new session.
      processedEventCountRef.current = 0
      setCopied(false)
    }
  }, [sessionId, prevSessionId, storageUserId])

  useEffect(() => {
    return () => {
      if (copiedResetTimeoutRef.current !== null) {
        window.clearTimeout(copiedResetTimeoutRef.current)
      }
    }
  }, [])

  // Save events to localStorage whenever they change.
  // Persist only events that match the active session to prevent cross-session bleed.
  useEffect(() => {
    if (!sessionId) {
      return
    }

    const sessionScopedEvents = events.filter((event) => event.sessionId === sessionId)
    if (sessionScopedEvents.length > 0) {
      saveAuditEventsToStorage(storageUserId, sessionId, sessionScopedEvents)
      return
    }

    // If there are no events for this session, clear any stale persisted data.
    clearAuditEventsFromStorage(storageUserId, sessionId)
  }, [events, sessionId, storageUserId])

  // Update events when initialEvents prop changes (for testing)
  useEffect(() => {
    if (initialEvents.length > 0 && sessionId === prevSessionId) {
      setEvents(initialEvents)
    }
  }, [initialEvents, sessionId, prevSessionId])

  // T027: Process SSE events and add audit events to state
  useEffect(() => {
    const eventStreamWasReplaced = (
      processedEventStreamVersionRef.current !== eventStreamVersion
    )
    const transcriptWasDurablyReconciled = (
      processedDurableReconciliationVersionRef.current !== durableReconciliationVersion
    )

    // Process only appended events unless the hook replaced the retained
    // transcript during durable replay reconciliation. A replacement must be
    // parsed from the beginning even when its length is equal to the old one.
    if (
      !transcriptWasDurablyReconciled
      && (eventStreamWasReplaced || processedEventCountRef.current > sseEvents.length)
    ) {
      processedEventCountRef.current = 0
    }
    const newEvents = transcriptWasDurablyReconciled
      ? sseEvents
      : sseEvents.slice(processedEventCountRef.current)
    const parsedEvents: AuditEvent[] = []

    newEvents.forEach((sseEvent: SSEEvent) => {
      // Filter for audit event types only
      if (!isAuditEvent(sseEvent.type)) {
        return
      }

      // Parse SSE event to AuditEvent
      try {
        const eventSessionId = getStreamEventSessionId(sseEvent)

        // Ensure event has required fields for parseSSEEvent
        if (!sseEvent.timestamp || !eventSessionId) {
          console.warn('🔍 [AUDIT] Skipping event missing required fields:', sseEvent)
          return
        }

        const auditEvent = parseSSEEvent({
          type: sseEvent.type as AuditEventType,
          timestamp: sseEvent.timestamp,
          session_id: eventSessionId,
          turn_id: typeof sseEvent.turn_id === 'string' ? sseEvent.turn_id : undefined,
          details: sseEvent.details || {}
        })

        // Only add events matching current session
        if (auditEvent.sessionId === sessionId) {
          parsedEvents.push(auditEvent)
        }
      } catch (err) {
        console.error('🔍 [AUDIT] Failed to parse audit event:', err, sseEvent)
      }
    })

    const malformedDurableEvent = transcriptWasDurablyReconciled
      ? parsedEvents.find(event => !event.turnId)
      : undefined
    if (malformedDurableEvent) {
      console.error(
        '[AUDIT] Skipping durable reconciliation with an audit event missing turn_id:',
        malformedDurableEvent,
      )
    } else if (transcriptWasDurablyReconciled && parsedEvents.length > 0) {
      const reconciledTurnIds = new Set(
        parsedEvents.flatMap(event => event.turnId ? [event.turnId] : []),
      )
      setEvents(previous => [
        ...previous.filter(event => !event.turnId || !reconciledTurnIds.has(event.turnId)),
        ...parsedEvents,
      ])
    } else if (parsedEvents.length > 0) {
      setEvents(prev => [...prev, ...parsedEvents])
    }

    // Mark all events as processed
    processedEventCountRef.current = sseEvents.length
    processedEventStreamVersionRef.current = eventStreamVersion
    processedDurableReconciliationVersionRef.current = durableReconciliationVersion
  }, [
    sseEvents,
    eventStreamVersion,
    durableReconciliationVersion,
    sessionId,
    isAuditEvent,
  ])

  // Auto-scroll to bottom when new events arrive (scoped to the panel's own scroll container)
  useEffect(() => {
    const container = eventsContainerRef.current
    if (!container || events.length === 0) {
      return
    }
    if (typeof container.scrollTo === 'function') {
      container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' })
    } else {
      container.scrollTop = container.scrollHeight
    }
  }, [events])

  // Handle copy button click
  const handleCopy = async () => {
    const formattedText = events.map(event => formatAuditEvent(event)).join('\n')

    try {
      await copyText(formattedText)
      setCopied(true)
      if (copiedResetTimeoutRef.current !== null) {
        window.clearTimeout(copiedResetTimeoutRef.current)
      }
      copiedResetTimeoutRef.current = window.setTimeout(() => {
        setCopied(false)
        copiedResetTimeoutRef.current = null
      }, 2000)
    } catch (err) {
      console.error('Failed to copy audit events:', err)
    }
  }

  // Handle clear button click
  const handleClear = () => {
    setCopied(false)
    if (copiedResetTimeoutRef.current !== null) {
      window.clearTimeout(copiedResetTimeoutRef.current)
      copiedResetTimeoutRef.current = null
    }

    // Clear events from state
    setEvents([])

    // Clear from localStorage
    if (sessionId) {
      clearAuditEventsFromStorage(storageUserId, sessionId)
    }

    // Mark all current SSE events as processed to prevent them from being re-added
    // This preserves the "most recent index processed" marker so the effect sees
    // no new items after a clear and leaves the panel empty until fresh events arrive
    processedEventCountRef.current = sseEvents.length

    // Call optional callback if provided
    if (onClear) {
      onClear()
    }
  }

  const hasEvents = events.length > 0
  const actionButtonSx = {
    minWidth: '88px',
    textTransform: 'none',
    fontSize: '0.75rem',
    px: '10px',
    py: '4px',
  } as const
  const neutralButtonSx = {
    borderColor: alpha(theme.palette.text.secondary, 0.35),
    color: theme.palette.text.secondary,
    '&:hover': {
      borderColor: alpha(theme.palette.text.secondary, 0.55),
      backgroundColor: theme.palette.action.hover,
    },
    '&:disabled': {
      borderColor: alpha(theme.palette.action.disabled, 0.4),
      color: theme.palette.action.disabled,
    },
  } as const
  const runIndicatorSx = {
    minHeight: '30px',
    px: '10px',
    py: '4px',
    display: isStreaming ? 'inline-flex' : 'none',
    alignItems: 'center',
    gap: '7px',
    borderRadius: '4px',
    border: `1px solid ${alpha(theme.palette.success.main, 0.42)}`,
    backgroundColor: alpha(theme.palette.success.main, theme.palette.mode === 'dark' ? 0.14 : 0.1),
    color: theme.palette.success.main,
    fontSize: '0.75rem',
    fontWeight: 700,
    lineHeight: 1.2,
    whiteSpace: 'nowrap',
    boxShadow: `0 0 0 1px ${alpha(theme.palette.success.main, 0.04)}, 0 8px 20px ${alpha(theme.palette.success.main, theme.palette.mode === 'dark' ? 0.12 : 0.08)}`,
    '@keyframes auditRunDotPulse': {
      '0%, 100%': {
        transform: 'scale(0.82)',
        opacity: 0.52,
      },
      '50%': {
        transform: 'scale(1.12)',
        opacity: 1,
      },
    },
    '@media (prefers-reduced-motion: reduce)': {
      '& .audit-run-indicator-dot': {
        animation: 'none',
      },
    },
  } as const
  const legendItems = [
    { label: 'In Progress', color: alpha(theme.palette.info.main, 0.58) },
    { label: 'Processing', color: alpha(theme.palette.secondary.main, 0.58) },
    { label: 'Success', color: alpha(theme.palette.success.main, 0.58) },
    { label: 'Error', color: alpha(theme.palette.error.main, 0.58) }
  ]

  return (
    <Box
      data-testid="audit-panel"
      data-session-id={sessionId || 'null'}
      className={className}
      sx={{
        height: '100%',
        display: 'flex',
        flexDirection: 'column',
        position: 'relative',
        backgroundColor: 'transparent',
        borderRadius: '4px'
      }}
    >
      {/* Events container with scroll */}
      <Box
        ref={eventsContainerRef}
        data-testid="audit-events-container"
        sx={{
          flex: 1,
          minHeight: 0,
          overflowY: 'auto',
          overflowX: 'hidden',
          padding: '1.5rem',
          paddingBottom: '60px', // Space for buttons
          scrollBehavior: 'smooth',
          borderTop: `1px solid ${theme.palette.divider}`,
          borderBottom: `1px solid ${theme.palette.divider}`,
          // Custom scrollbar styling to match chat panel
          '&::-webkit-scrollbar': {
            width: '8px'
          },
          '&::-webkit-scrollbar-track': {
            background: alpha(theme.palette.text.secondary, 0.12),
            borderRadius: '4px'
          },
          '&::-webkit-scrollbar-thumb': {
            background: alpha(theme.palette.text.secondary, 0.24),
            borderRadius: '4px'
          },
          '&::-webkit-scrollbar-thumb:hover': {
            background: alpha(theme.palette.text.secondary, 0.36)
          }
        }}
      >
        {!hasEvents ? (
          <Typography
            variant="body2"
            sx={{
              textAlign: 'center',
              color: theme.palette.text.secondary,
              fontStyle: 'italic',
              padding: '2rem',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              height: '100%'
            }}
          >
            No audit events yet. Start a conversation to see AI agent activity in real-time.
          </Typography>
        ) : (
          <>
            {events.map((event, index) => (
              <AuditEventItem
                key={event.id}
                event={event}
                isLatest={isStreaming && index === events.length - 1}
              />
            ))}
          </>
        )}
      </Box>

      {/* Button container at bottom-left */}
      <Box
        sx={{
          position: 'absolute',
          bottom: '12px',
          left: '12px',
          right: '12px',
          display: 'flex',
          gap: '8px',
          alignItems: 'center',
          flexWrap: 'wrap',
          zIndex: 10
        }}
      >
        {/* Copy button */}
        <Button
          data-testid="copy-button"
          variant="outlined"
          size="small"
          startIcon={<ContentCopyIcon fontSize="small" />}
          onClick={handleCopy}
          disabled={!hasEvents}
          sx={{
            ...actionButtonSx,
            ...neutralButtonSx,
          }}
        >
          {copied ? 'Copied!' : 'Copy'}
        </Button>

        {/* Clear button */}
        <Button
          data-testid="clear-button"
          variant="outlined"
          size="small"
          startIcon={<ClearIcon fontSize="small" />}
          onClick={handleClear}
          disabled={!hasEvents}
          sx={{
            ...actionButtonSx,
            ...neutralButtonSx,
          }}
        >
          Clear
        </Button>

        {/* Stop button (aligned with Copy/Clear) */}
        <Button
          data-testid="stop-button"
          variant="outlined"
          size="small"
          onClick={() => {
            if (onStop) {
              onStop()
            }
          }}
          disabled={!isStreaming || !onStop}
          sx={{
            ...actionButtonSx,
            minWidth: '78px',
            borderColor: alpha(theme.palette.error.main, 0.4),
            color: theme.palette.error.main,
            backgroundColor: alpha(theme.palette.error.main, 0.08),
            '&:hover': {
              borderColor: alpha(theme.palette.error.main, 0.6),
              backgroundColor: alpha(theme.palette.error.main, 0.12)
            },
            '&:disabled': {
              borderColor: alpha(theme.palette.error.main, 0.18),
              color: alpha(theme.palette.error.main, 0.36)
            }
          }}
        >
          Stop
        </Button>

        <Box
          data-testid="active-run-indicator"
          role="status"
          aria-live="polite"
          aria-label="Curation run in progress"
          sx={runIndicatorSx}
        >
          <Box
            className="audit-run-indicator-dot"
            aria-hidden="true"
            sx={{
              width: 8,
              height: 8,
              borderRadius: '50%',
              backgroundColor: theme.palette.success.main,
              boxShadow: `0 0 0 4px ${alpha(theme.palette.success.main, 0.14)}`,
              animation: 'auditRunDotPulse 1.4s ease-in-out infinite',
              flexShrink: 0,
            }}
          />
          Running
        </Box>

        {/* Legend (aligned with controls) */}
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, marginLeft: '8px', flexWrap: 'nowrap' }}>
          {legendItems.map(item => (
            <Box key={item.label} sx={{ display: 'flex', alignItems: 'center', gap: 0.4 }}>
              <Box
                sx={{
                  width: 10,
                  height: 10,
                  borderRadius: '50%',
                  backgroundColor: item.color,
                  border: `1px solid ${alpha(theme.palette.text.primary, 0.24)}`,
                  flexShrink: 0
                }}
              />
              <span style={{ color: theme.palette.text.secondary, fontSize: '0.75rem', whiteSpace: 'nowrap' }}>{item.label}</span>
            </Box>
          ))}
        </Box>
      </Box>
    </Box>
  )
}

export default AuditPanel
