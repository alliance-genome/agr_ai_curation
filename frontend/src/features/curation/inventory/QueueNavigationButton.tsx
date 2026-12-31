import { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import NavigateNextRoundedIcon from '@mui/icons-material/NavigateNextRounded'
import { Alert, Button, CircularProgress, Stack } from '@mui/material'

import {
  buildCurationQueueNavigationStateFromContext,
  type CurationInventoryReturnState,
  type CurationQueueNavigationRequest,
  saveCurationInventoryReturnSnapshot,
  useCurationNextSessionMutation,
} from '../services/curationQueueNavigationService'

export interface QueueNavigationNotice {
  severity: 'info' | 'error'
  message: string
}

interface QueueNavigationButtonProps {
  request: CurationQueueNavigationRequest
  onStatusNotice?: (notice: QueueNavigationNotice | null) => void
  getInventoryReturn?: () => CurationInventoryReturnState
}

export default function QueueNavigationButton({
  request,
  onStatusNotice,
  getInventoryReturn,
}: QueueNavigationButtonProps) {
  const navigate = useNavigate()
  const nextSessionMutation = useCurationNextSessionMutation()
  const [notice, setNotice] = useState<QueueNavigationNotice | null>(null)
  const [isQueueExhausted, setIsQueueExhausted] = useState(false)
  const requestKey = useMemo(() => JSON.stringify(request), [request])

  useEffect(() => {
    setNotice(null)
    setIsQueueExhausted(false)
    onStatusNotice?.(null)
  }, [requestKey, onStatusNotice])

  function updateNotice(nextNotice: QueueNavigationNotice | null) {
    setNotice(nextNotice)
    onStatusNotice?.(nextNotice)
  }

  async function handleNavigateToNextSession() {
    updateNotice(null)

    try {
      const response = await nextSessionMutation.mutateAsync({
        ...request,
        direction: 'next',
      })

      if (!response.session) {
        setIsQueueExhausted(true)
        updateNotice({
          severity: 'info',
          message: 'No more sessions match the current queue.',
        })
        return
      }

      const activeFlowRunId =
        response.queue_context.filters?.flow_run_id?.trim()
        || request.filters?.flow_run_id?.trim()
        || null
      const search = activeFlowRunId ? `?flow_run_id=${encodeURIComponent(activeFlowRunId)}` : ''
      const inventoryReturn = getInventoryReturn?.() ?? null
      if (inventoryReturn) {
        saveCurationInventoryReturnSnapshot({
          ...inventoryReturn,
          sessionId: response.session.session_id,
        })
      }
      navigate(`/curation/${response.session.session_id}${search}`, {
        state: buildCurationQueueNavigationStateFromContext(
          response.queue_context,
          inventoryReturn
            ? {
                ...inventoryReturn,
                sessionId: response.session.session_id,
              }
            : null,
        ),
      })
    } catch (error) {
      updateNotice({
        severity: 'error',
        message: error instanceof Error ? error.message : 'Unable to load the next session.',
      })
    }
  }

  const isLoading = nextSessionMutation.isPending

  const button = (
    <Button
      color="primary"
      disabled={isLoading || isQueueExhausted}
      endIcon={
        isLoading
          ? <CircularProgress color="inherit" size={14} />
          : <NavigateNextRoundedIcon sx={{ fontSize: 18 }} />
      }
      onClick={() => {
        void handleNavigateToNextSession()
      }}
      size="small"
      sx={{
        height: 30,
        minHeight: 30,
        px: 1.5,
        borderRadius: '6px',
        fontSize: '0.75rem',
        fontWeight: 500,
        whiteSpace: 'nowrap',
      }}
      variant="contained"
    >
      Next in queue
    </Button>
  )

  if (onStatusNotice) {
    return button
  }

  return (
    <Stack spacing={0.75} sx={{ alignItems: { xs: 'stretch', sm: 'flex-end' } }}>
      {button}
      {notice ? (
        <Alert severity={notice.severity} sx={{ py: 0 }}>
          {notice.message}
        </Alert>
      ) : null}
    </Stack>
  )
}
