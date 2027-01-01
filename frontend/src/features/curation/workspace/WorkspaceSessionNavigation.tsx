import { useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import NavigateBeforeRoundedIcon from '@mui/icons-material/NavigateBeforeRounded'
import NavigateNextRoundedIcon from '@mui/icons-material/NavigateNextRounded'
import { Box, CircularProgress, IconButton, Tooltip } from '@mui/material'
import { alpha } from '@mui/material/styles'

import type {
  CurationNextSessionResponse,
  CurationQueueContext,
} from '../types'
import {
  buildCurationQueueNavigationStateFromContext,
  type CurationInventoryReturnState,
  type CurationQueueNavigationRequest,
  useCurationNextSessionQuery,
} from '../services/curationQueueNavigationService'

interface WorkspaceSessionNavigationProps {
  currentSessionId: string
  queueRequest?: CurationQueueNavigationRequest | null
  queueContext?: CurationQueueContext | null
  inventoryReturn?: CurationInventoryReturnState | null
}

interface QueuePositionSummary {
  position: number | null
  totalSessions: number | null
}

function deriveQueuePositionSummary(
  queueContext: CurationQueueContext | null | undefined,
  previousResponse: CurationNextSessionResponse | undefined,
  nextResponse: CurationNextSessionResponse | undefined,
): QueuePositionSummary {
  if (typeof queueContext?.position === 'number') {
    return {
      position: queueContext.position,
      totalSessions: queueContext.total_sessions ?? null,
    }
  }

  if (typeof nextResponse?.queue_context.position === 'number') {
    return {
      position: nextResponse.session
        ? nextResponse.queue_context.position - 1
        : nextResponse.queue_context.position,
      totalSessions: nextResponse.queue_context.total_sessions ?? null,
    }
  }

  if (typeof previousResponse?.queue_context.position === 'number') {
    return {
      position: previousResponse.session
        ? previousResponse.queue_context.position + 1
        : previousResponse.queue_context.position,
      totalSessions: previousResponse.queue_context.total_sessions ?? null,
    }
  }

  return {
    position: null,
    totalSessions: null,
  }
}

function resolveQueueStatusMessage(
  isLoading: boolean,
  errorMessage: string | null,
  queuePositionSummary: QueuePositionSummary,
): string {
  if (errorMessage) {
    return errorMessage
  }

  if (isLoading) {
    return 'Loading queue navigation...'
  }

  if (
    typeof queuePositionSummary.position === 'number' &&
    typeof queuePositionSummary.totalSessions === 'number'
  ) {
    return `Queue ${queuePositionSummary.position} of ${queuePositionSummary.totalSessions}`
  }

  return 'Move through the current filtered queue'
}

export default function WorkspaceSessionNavigation({
  currentSessionId,
  queueRequest,
  queueContext,
  inventoryReturn,
}: WorkspaceSessionNavigationProps) {
  const navigate = useNavigate()
  const previousQuery = useCurationNextSessionQuery(
    {
      ...(queueRequest ?? {}),
      current_session_id: currentSessionId,
      direction: 'previous',
    },
    {
      enabled: Boolean(queueRequest),
    },
  )
  const nextQuery = useCurationNextSessionQuery(
    {
      ...(queueRequest ?? {}),
      current_session_id: currentSessionId,
      direction: 'next',
    },
    {
      enabled: Boolean(queueRequest),
    },
  )

  const errorMessage = previousQuery.error instanceof Error
    ? previousQuery.error.message
    : nextQuery.error instanceof Error
      ? nextQuery.error.message
      : null
  const isLoading = previousQuery.isLoading || nextQuery.isLoading
  const queuePositionSummary = useMemo(
    () => deriveQueuePositionSummary(queueContext, previousQuery.data, nextQuery.data),
    [nextQuery.data, previousQuery.data, queueContext],
  )

  if (!queueRequest) {
    return null
  }

  const statusMessage = resolveQueueStatusMessage(
    isLoading,
    errorMessage,
    queuePositionSummary,
  )

  function handleQueueNavigation(response: CurationNextSessionResponse | undefined) {
    if (!response?.session) {
      return
    }

    const activeFlowRunId =
      response.queue_context.filters?.flow_run_id?.trim()
      || queueRequest?.filters?.flow_run_id?.trim()
      || null
    const search = activeFlowRunId ? `?flow_run_id=${encodeURIComponent(activeFlowRunId)}` : ''
    navigate(`/curation/${response.session.session_id}${search}`, {
      state: buildCurationQueueNavigationStateFromContext(response.queue_context, inventoryReturn),
    })
  }

  const previousButtonDisabled = isLoading || !previousQuery.data?.session
  const nextButtonDisabled = isLoading || !nextQuery.data?.session
  const compactLabel =
    typeof queuePositionSummary.position === 'number' &&
    typeof queuePositionSummary.totalSessions === 'number'
      ? `${queuePositionSummary.position} / ${queuePositionSummary.totalSessions}`
      : errorMessage
        ? '!'
        : 'Queue'

  return (
    <Tooltip title={statusMessage}>
      <Box
        aria-label={statusMessage}
        data-testid="workspace-queue-stepper"
        role="group"
        sx={(theme) => ({
          display: 'inline-flex',
          alignItems: 'center',
          height: 30,
          borderRadius: '6px',
          border: `1px solid ${theme.palette.divider}`,
          backgroundColor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.common.white, 0.05)
            : theme.palette.background.paper,
          overflow: 'hidden',
          flexShrink: 0,
        })}
      >
        <IconButton
          aria-label="Previous session"
          disabled={previousButtonDisabled}
          onClick={() => handleQueueNavigation(previousQuery.data)}
          size="small"
          sx={{ borderRadius: 0, width: 26, height: 28, p: 0 }}
        >
          <NavigateBeforeRoundedIcon sx={{ fontSize: 16 }} />
        </IconButton>
        <Box
          component="span"
          sx={(theme) => ({
            px: 1,
            fontSize: '0.6875rem',
            fontWeight: 500,
            color: errorMessage ? theme.palette.error.main : theme.palette.text.secondary,
            borderLeft: `1px solid ${theme.palette.divider}`,
            borderRight: `1px solid ${theme.palette.divider}`,
            lineHeight: '28px',
            whiteSpace: 'nowrap',
          })}
        >
          {isLoading ? <CircularProgress size={11} /> : compactLabel}
        </Box>
        <IconButton
          aria-label="Next session"
          disabled={nextButtonDisabled}
          onClick={() => handleQueueNavigation(nextQuery.data)}
          size="small"
          sx={{ borderRadius: 0, width: 26, height: 28, p: 0 }}
        >
          <NavigateNextRoundedIcon sx={{ fontSize: 16 }} />
        </IconButton>
      </Box>
    </Tooltip>
  )
}
