import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import AutoAwesomeOutlinedIcon from '@mui/icons-material/AutoAwesomeOutlined'
import CheckRoundedIcon from '@mui/icons-material/CheckRounded'
import ContentCopyRoundedIcon from '@mui/icons-material/ContentCopyRounded'
import FingerprintIcon from '@mui/icons-material/Fingerprint'
import RateReviewOutlinedIcon from '@mui/icons-material/RateReviewOutlined'
import { Box, Button, Tooltip } from '@mui/material'
import type { SxProps, Theme } from '@mui/material/styles'

import ReviewAndCurateButton from '@/features/curation/components/ReviewAndCurateButton'
import type { CurationWorkspaceLaunchTarget } from '@/features/curation/navigation/openCurationWorkspace'

import { copyText } from './copyText'

const COPY_FEEDBACK_DURATION_MS = 1500

interface MessageActionsProps {
  messageContent: string
  sessionId?: string
  traceId?: string
  isLatest?: boolean
  onFeedbackClick: () => void
  reviewAndCurateTarget?: CurationWorkspaceLaunchTarget | null
  onReviewAndCurateOpened?: (sessionId: string) => void
}

const footerActionSx: SxProps<Theme> = (theme) => ({
  minWidth: 0,
  minHeight: 24,
  height: 24,
  px: 0.75,
  py: 0,
  borderRadius: '6px',
  fontSize: '0.75rem',
  fontWeight: 500,
  lineHeight: 1.2,
  color: theme.palette.text.secondary,
  textTransform: 'none',
  whiteSpace: 'nowrap',
  '& .MuiButton-startIcon': {
    mr: 0.5,
    ml: 0,
  },
  '&:hover': {
    color: theme.palette.text.primary,
    backgroundColor: theme.palette.action.hover,
  },
  '&:focus-visible': {
    outline: `2px solid ${theme.palette.primary.main}`,
    outlineOffset: 2,
  },
  '@media (hover: none)': {
    minHeight: 44,
    height: 44,
    px: 1,
  },
})

const copiedActionSx: SxProps<Theme> = (theme) => ({
  ...((typeof footerActionSx === 'function' ? footerActionSx(theme) : footerActionSx) as Record<string, unknown>),
  color: theme.palette.mode === 'dark' ? theme.palette.success.light : theme.palette.success.dark,
  '&:hover': {
    color: theme.palette.mode === 'dark' ? theme.palette.success.light : theme.palette.success.dark,
    backgroundColor: theme.palette.action.hover,
  },
})

const srOnlySx = {
  position: 'absolute',
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: 'hidden',
  clip: 'rect(0, 0, 0, 0)',
  whiteSpace: 'nowrap',
  border: 0,
} as const

function MessageActions({
  messageContent,
  sessionId,
  traceId,
  isLatest = true,
  onFeedbackClick,
  reviewAndCurateTarget,
  onReviewAndCurateOpened,
}: MessageActionsProps) {
  const navigate = useNavigate()
  const [copiedTarget, setCopiedTarget] = useState<'message' | 'trace' | null>(null)
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (copyTimerRef.current) {
        clearTimeout(copyTimerRef.current)
        copyTimerRef.current = null
      }
    }
  }, [])

  const showCopiedFeedback = (target: 'message' | 'trace') => {
    if (!mountedRef.current) {
      return
    }
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current)
    }
    setCopiedTarget(target)
    copyTimerRef.current = setTimeout(() => {
      copyTimerRef.current = null
      if (mountedRef.current) {
        setCopiedTarget(null)
      }
    }, COPY_FEEDBACK_DURATION_MS)
  }

  const handleCopyMessage = () => {
    copyText(messageContent)
      .then(() => {
        showCopiedFeedback('message')
      })
      .catch((err) => {
        console.error('Failed to copy:', err)
      })
  }

  const handleCopyTraceId = () => {
    if (!traceId) {
      return
    }
    copyText(traceId)
      .then(() => {
        showCopiedFeedback('trace')
      })
      .catch((err) => {
        console.error('Failed to copy trace ID:', err)
      })
  }

  const handleOpenInAgentStudio = () => {
    const params = new URLSearchParams()

    if (sessionId?.trim()) {
      params.set('session_id', sessionId.trim())
    }

    if (traceId?.trim()) {
      params.set('trace_id', traceId.trim())
    }

    const query = params.toString()
    navigate(query ? `/agent-studio?${query}` : '/agent-studio')
  }

  const messageCopied = copiedTarget === 'message'
  const traceCopied = copiedTarget === 'trace'
  const liveAnnouncement = messageCopied
    ? 'Message copied'
    : traceCopied
      ? 'Debug ID copied'
      : ''

  return (
    <Box
      className="message-actions"
      role="group"
      aria-label="Message actions"
      data-latest={isLatest ? 'true' : 'false'}
      sx={{
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: 0.25,
        mt: 0.5,
        minHeight: 24,
        opacity: isLatest ? 1 : 0.62,
        transition: 'opacity 150ms ease',
        '&:hover, &:focus-within': {
          opacity: 1,
        },
        '@media (hover: none)': {
          opacity: 1,
        },
      }}
    >
      {reviewAndCurateTarget && (
        <ReviewAndCurateButton
          sessionId={reviewAndCurateTarget.sessionId}
          documentId={reviewAndCurateTarget.documentId}
          flowRunId={reviewAndCurateTarget.flowRunId}
          originSessionId={reviewAndCurateTarget.originSessionId}
          adapterKeys={reviewAndCurateTarget.adapterKeys}
          size="small"
          variant="text"
          color="primary"
          sx={(theme) => ({
            ...((typeof footerActionSx === 'function' ? footerActionSx(theme) : footerActionSx) as Record<string, unknown>),
            color: theme.palette.primary.main,
            '&:hover': {
              color: theme.palette.primary.main,
              backgroundColor: theme.palette.action.hover,
            },
          })}
          onOpened={onReviewAndCurateOpened}
        />
      )}

      <Tooltip describeChild title="Copy message">
        <Button
          type="button"
          size="small"
          variant="text"
          onClick={handleCopyMessage}
          startIcon={
            messageCopied
              ? <CheckRoundedIcon sx={{ fontSize: 16 }} />
              : <ContentCopyRoundedIcon sx={{ fontSize: 16 }} />
          }
          sx={messageCopied ? copiedActionSx : footerActionSx}
        >
          {messageCopied ? 'Copied' : 'Copy'}
        </Button>
      </Tooltip>

      <Tooltip describeChild title="Provide feedback">
        <Button
          type="button"
          size="small"
          variant="text"
          onClick={onFeedbackClick}
          startIcon={<RateReviewOutlinedIcon sx={{ fontSize: 16 }} />}
          sx={footerActionSx}
        >
          Feedback
        </Button>
      </Tooltip>

      <Tooltip describeChild title="Open in Agent Studio">
        <Button
          type="button"
          size="small"
          variant="text"
          onClick={handleOpenInAgentStudio}
          startIcon={<AutoAwesomeOutlinedIcon sx={{ fontSize: 16 }} />}
          sx={footerActionSx}
        >
          Agent Studio
        </Button>
      </Tooltip>

      {traceId && (
        <Tooltip describeChild title="Copy debug trace ID">
          <Button
            type="button"
            size="small"
            variant="text"
            onClick={handleCopyTraceId}
            startIcon={
              traceCopied
                ? <CheckRoundedIcon sx={{ fontSize: 16 }} />
                : <FingerprintIcon sx={{ fontSize: 16 }} />
            }
            sx={traceCopied ? copiedActionSx : footerActionSx}
          >
            {traceCopied ? 'Copied' : 'Debug ID'}
          </Button>
        </Tooltip>
      )}

      <Box component="span" aria-live="polite" aria-atomic="true" sx={srOnlySx}>
        {liveAnnouncement}
      </Box>
    </Box>
  )
}

export default MessageActions
