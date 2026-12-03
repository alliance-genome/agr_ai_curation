import { useRef, useState } from 'react'
import {
  Alert,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from '@mui/material'

import type { RetirableRecord } from '../types'
import { retireRecord } from '../services/validationHistoryService'

export interface RemoveRecordDialogProps {
  open: boolean
  recordLabel: string
  record: RetirableRecord
  beforeChange: () => Promise<void>
  onChanged: () => void | Promise<void>
  onClose: () => void
}

export default function RemoveRecordDialog({
  open,
  recordLabel,
  record,
  beforeChange,
  onChanged,
  onClose,
}: RemoveRecordDialogProps) {
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const inFlightRef = useRef(false)
  const pendingRef = useRef<{ id: string; reason: string; version: number } | null>(null)

  const trimmedReason = reason.trim()
  const actionPending = busy || refreshing

  const handleClose = () => {
    if (actionPending) return
    pendingRef.current = null
    setError(null)
    onClose()
  }

  const handleReasonChange = (nextReason: string) => {
    setReason(nextReason)
    if (pendingRef.current && pendingRef.current.reason !== nextReason) {
      pendingRef.current = null
    }
  }

  const handleRefresh = async () => {
    if (inFlightRef.current || actionPending) return
    inFlightRef.current = true
    setRefreshing(true)
    setError(null)
    try {
      await onChanged()
      pendingRef.current = null
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Unable to refresh record state.')
    } finally {
      inFlightRef.current = false
      setRefreshing(false)
    }
  }

  const handleSubmit = async () => {
    if (inFlightRef.current || actionPending || !trimmedReason) return
    inFlightRef.current = true
    setBusy(true)
    setError(null)
    try {
      if (
        !pendingRef.current
        || pendingRef.current.version !== record.version
        || pendingRef.current.reason !== reason
      ) {
        await beforeChange()
        pendingRef.current = { id: crypto.randomUUID(), reason, version: record.version }
      }
      await retireRecord(
        record.envelope_id,
        record.target_id,
        pendingRef.current.version,
        pendingRef.current.reason,
        pendingRef.current.id,
      )
      await onChanged()
      pendingRef.current = null
      onClose()
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Unable to remove this record.')
    } finally {
      inFlightRef.current = false
      setBusy(false)
    }
  }

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="remove-record-dialog-title"
    >
      <DialogTitle id="remove-record-dialog-title">Remove record</DialogTitle>
      <DialogContent dividers>
        <Stack spacing={1.5}>
          <Typography variant="body2">
            Removing <strong>{recordLabel}</strong> excludes it from active results so remaining
            accepted records can be exported or prepared for curation.
          </Typography>
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            Its extraction and review history are kept. You can restore it anytime from Retired
            records.
          </Typography>
          <TextField
            autoFocus
            disabled={actionPending}
            fullWidth
            label="Reason for removing"
            minRows={3}
            multiline
            onChange={(event) => handleReasonChange(event.target.value)}
            required
            value={reason}
          />
          {error ? (
            <Alert
              severity="error"
              action={(
                <Button
                  color="inherit"
                  disabled={actionPending}
                  onClick={() => void handleRefresh()}
                  size="small"
                >
                  {refreshing ? 'Refreshing...' : 'Refresh'}
                </Button>
              )}
            >
              {error}
            </Alert>
          ) : null}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button disabled={actionPending} onClick={handleClose}>
          Cancel
        </Button>
        <Button
          color="error"
          disabled={actionPending || !trimmedReason}
          onClick={() => void handleSubmit()}
          variant="contained"
        >
          {busy ? 'Removing...' : 'Remove record'}
        </Button>
      </DialogActions>
    </Dialog>
  )
}
