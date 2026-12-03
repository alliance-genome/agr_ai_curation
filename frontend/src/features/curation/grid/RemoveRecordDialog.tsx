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
  const [error, setError] = useState<string | null>(null)
  const pendingRef = useRef<{ id: string; reason: string } | null>(null)

  const trimmedReason = reason.trim()

  const handleClose = () => {
    if (busy) return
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

  const handleSubmit = async () => {
    if (busy || !trimmedReason) return
    setBusy(true)
    setError(null)
    try {
      if (!pendingRef.current) {
        await beforeChange()
        pendingRef.current = { id: crypto.randomUUID(), reason }
      }
      await retireRecord(
        record.envelope_id,
        record.target_id,
        record.version,
        pendingRef.current.reason,
        pendingRef.current.id,
      )
      pendingRef.current = null
      await onChanged()
      onClose()
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Unable to remove this record.')
    } finally {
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
            disabled={busy}
            fullWidth
            label="Reason for removing"
            minRows={3}
            multiline
            onChange={(event) => handleReasonChange(event.target.value)}
            placeholder="e.g. Background allele mentioned in discussion, not from this study."
            required
            value={reason}
          />
          {error ? <Alert severity="error">{error}</Alert> : null}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button disabled={busy} onClick={handleClose}>
          Cancel
        </Button>
        <Button
          color="error"
          disabled={busy || !trimmedReason}
          onClick={() => void handleSubmit()}
          variant="contained"
        >
          {busy ? 'Removing...' : 'Remove record'}
        </Button>
      </DialogActions>
    </Dialog>
  )
}
