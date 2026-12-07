import { useEffect, useState } from 'react'
import MoreVertIcon from '@mui/icons-material/MoreVert'
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import RemoveRecordDialog from '@/features/curation/grid/RemoveRecordDialog'
import RetiredRecordsPanel from '@/features/curation/grid/RetiredRecordsPanel'
import { formatCurationPendingSupplementsWarning } from '@/features/documents/pendingSupplements'
import type {
  CurationPrepPreview,
  PendingPrepRecord,
} from '@/features/curation/services/curationPrepService'

interface PrepScopeConfirmationDialogProps {
  open: boolean
  preview: CurationPrepPreview | null
  visibleConversationMessageCount?: number | null
  supplementalNotice?: string | null
  loading: boolean
  submitting: boolean
  error: string | null
  onClose: () => void
  onConfirm: () => Promise<void> | void
  onRefreshPreview?: () => Promise<void> | void
}
function humanizeScopeValue(value: string) {
  return value
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function displayScopeValues(values: string[]) {
  return values
    .map((value) => value.trim())
    .filter(Boolean)
    .map(humanizeScopeValue)
}

const metricLabelSx = { fontSize: '0.75rem', color: 'text.secondary' } as const

function ScopePill({ label, values }: { label: string; values: string[] }) {
  const displayValues = displayScopeValues(values)

  if (displayValues.length === 0) {
    return null
  }

  return (
    <Box
      sx={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 1,
        px: 1.5,
        py: 0.75,
        borderRadius: 999,
        bgcolor: (theme) => alpha(theme.palette.primary.main, 0.12),
        color: 'primary.main',
        border: (theme) => `1px solid ${alpha(theme.palette.primary.main, 0.28)}`,
      }}
    >
      <Typography component="span" sx={{ fontWeight: 600, fontSize: '0.8rem' }}>
        {label}
      </Typography>
      <Typography component="span" sx={{ fontSize: '0.8rem' }}>
        {displayValues.join(', ')}
      </Typography>
    </Box>
  )
}

function PrepScopeConfirmationDialog({
  open,
  preview,
  visibleConversationMessageCount = null,
  supplementalNotice = null,
  loading,
  submitting,
  error,
  onClose,
  onConfirm,
  onRefreshPreview,
}: PrepScopeConfirmationDialogProps) {
  const [menuTarget, setMenuTarget] = useState<{
    anchorEl: HTMLElement
    record: PendingPrepRecord
  } | null>(null)
  const [removeTarget, setRemoveTarget] = useState<PendingPrepRecord | null>(null)

  const pendingRecords = preview?.pending_records ?? []
  const retiredRecords = preview?.retired_records ?? []
  const hasRecordSections = pendingRecords.length > 0 || retiredRecords.length > 0
  const activeRemoveRecord = open && removeTarget
    ? pendingRecords.find(
        (record) =>
          record.envelope_id === removeTarget.envelope_id
          && record.target_id === removeTarget.target_id,
      ) ?? null
    : null

  useEffect(() => {
    if (!open) {
      setMenuTarget(null)
      setRemoveTarget(null)
    }
  }, [open])

  useEffect(() => {
    if (removeTarget && !activeRemoveRecord) {
      setRemoveTarget(null)
    }
  }, [activeRemoveRecord, removeTarget])

  const confirmDisabled = loading || submitting || !preview?.ready
  const showsPartialPrepScope = Boolean(
    preview
      && (
        preview.preparable_candidate_count !== preview.candidate_count
        || preview.unscoped_candidate_count > 0
        || preview.adapter_keys.join(',') !== preview.discussed_adapter_keys.join(',')
      ),
  )
  const displayedConversationMessageCount = (
    typeof visibleConversationMessageCount === 'number'
      ? visibleConversationMessageCount
      : preview?.conversation_message_count ?? 0
  )

  const pendingSupplementsWarning = formatCurationPendingSupplementsWarning(
    preview?.pending_supplements ?? [],
    preview?.extraction_pending_supplements ?? [],
  )

  const refreshPreview = async () => {
    await onRefreshPreview?.()
  }

  return (
    <>
      <Dialog
        open={open}
        onClose={submitting ? undefined : onClose}
        maxWidth={hasRecordSections ? 'md' : 'sm'}
        fullWidth
        slotProps={{
          paper: {
            sx: {
              backgroundColor: 'background.paper',
              color: 'text.primary',
            },
          }
        }}
      >
        <DialogTitle>Prepare for Curation</DialogTitle>
        <DialogContent dividers={hasRecordSections}>
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2, pt: 1 }}>
            {error && <Alert severity="error">{error}</Alert>}

            {loading ? (
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, py: 2 }}>
                <CircularProgress size={20} />
                <Typography>Loading curation scope...</Typography>
              </Box>
            ) : preview ? (
              <>
                <Typography>{preview.summary_text}</Typography>

                <Box
                  sx={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
                    gap: 1.25,
                  }}
                >
                  <Box>
                    <Typography sx={metricLabelSx}>
                      {showsPartialPrepScope ? 'Ready candidates' : 'Candidates'}
                    </Typography>
                    <Typography sx={{ fontSize: '1.1rem', fontWeight: 600 }}>
                      {preview.preparable_candidate_count}
                    </Typography>
                  </Box>
                  {showsPartialPrepScope && (
                    <Box>
                      <Typography sx={metricLabelSx}>
                        Discussed
                      </Typography>
                      <Typography sx={{ fontSize: '1.1rem', fontWeight: 600 }}>
                        {preview.candidate_count}
                      </Typography>
                    </Box>
                  )}
                  {preview.unscoped_candidate_count > 0 && (
                    <Box>
                      <Typography sx={metricLabelSx}>
                        Unscoped
                      </Typography>
                      <Typography sx={{ fontSize: '1.1rem', fontWeight: 600 }}>
                        {preview.unscoped_candidate_count}
                      </Typography>
                    </Box>
                  )}
                  <Box>
                    <Typography sx={metricLabelSx}>
                      Extraction runs
                    </Typography>
                    <Typography sx={{ fontSize: '1.1rem', fontWeight: 600 }}>
                      {preview.extraction_result_count}
                    </Typography>
                  </Box>
                  <Box>
                    <Typography sx={metricLabelSx}>
                      Messages
                    </Typography>
                    <Typography sx={{ fontSize: '1.1rem', fontWeight: 600 }}>
                      {displayedConversationMessageCount}
                    </Typography>
                  </Box>
                </Box>

                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
                  <ScopePill
                    label={showsPartialPrepScope ? 'Ready adapters' : 'Adapters'}
                    values={preview.adapter_keys}
                  />
                  {showsPartialPrepScope ? (
                    <ScopePill label="Discussed adapters" values={preview.discussed_adapter_keys} />
                  ) : null}
                </Box>

                {pendingSupplementsWarning ? (
                  <Alert severity="warning" data-testid="prep-pending-supplements-warning">
                    {pendingSupplementsWarning}
                  </Alert>
                ) : null}

                {supplementalNotice ? (
                  <Alert severity="warning">{supplementalNotice}</Alert>
                ) : null}

                {!preview.ready && preview.blocking_reasons.length > 0 && (
                  preview.blocking_reasons[0] !== preview.summary_text
                    ? <Alert severity="warning">{preview.blocking_reasons[0]}</Alert>
                    : null
                )}

                {pendingRecords.length > 0 ? (
                  <Box
                    component="section"
                    aria-label="Pending records blocking preparation"
                    sx={{
                      border: 1,
                      borderColor: 'divider',
                      borderRadius: 1,
                      overflow: 'hidden',
                    }}
                  >
                    <Box
                      sx={{
                        px: 1.5,
                        py: 1,
                        borderBottom: 1,
                        borderColor: 'divider',
                        bgcolor: (theme) => alpha(theme.palette.warning.main, 0.1),
                      }}
                    >
                      <Typography variant="subtitle2">
                        Pending records blocking preparation ({pendingRecords.length})
                      </Typography>
                    </Box>
                    <Stack divider={<Box sx={{ borderBottom: 1, borderColor: 'divider' }} />}>
                      {pendingRecords.map((record) => (
                        <Box
                          key={`${record.envelope_id}:${record.target_id}`}
                          sx={{
                            display: 'flex',
                            alignItems: 'flex-start',
                            justifyContent: 'space-between',
                            gap: 1.5,
                            px: 1.5,
                            py: 1.25,
                          }}
                        >
                          <Stack spacing={0.5} sx={{ minWidth: 0, flex: 1 }}>
                            <Stack direction="row" spacing={1} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
                              <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
                                {record.label}
                              </Typography>
                              <Chip color="warning" label="Pending" size="small" variant="outlined" />
                            </Stack>
                            {record.reason ? (
                              <Typography variant="body2" sx={{ color: 'text.secondary', overflowWrap: 'anywhere' }}>
                                {record.reason}
                              </Typography>
                            ) : null}
                          </Stack>
                          <IconButton
                            aria-expanded={
                              open
                              && menuTarget?.record.envelope_id === record.envelope_id
                              && menuTarget?.record.target_id === record.target_id
                                ? 'true'
                                : undefined
                            }
                            aria-haspopup="menu"
                            aria-label={`More actions for ${record.label}`}
                            disabled={submitting}
                            onClick={(event) => {
                              setMenuTarget({ anchorEl: event.currentTarget, record })
                            }}
                            size="small"
                            title="More actions"
                          >
                            <MoreVertIcon fontSize="small" />
                          </IconButton>
                        </Box>
                      ))}
                    </Stack>
                  </Box>
                ) : null}

                {retiredRecords.length > 0 ? (
                  <RetiredRecordsPanel
                    records={retiredRecords}
                    beforeChange={async () => {}}
                    onChanged={refreshPreview}
                  />
                ) : null}
              </>
            ) : (
              <Typography>Unable to load the current curation scope.</Typography>
            )}
          </Box>
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button
            onClick={onClose}
            disabled={submitting}
            sx={{
              color: 'text.secondary',
              '&:hover': {
                backgroundColor: 'action.hover',
              },
            }}
          >
            Cancel
          </Button>
          <Button
            onClick={onConfirm}
            variant="contained"
            disabled={confirmDisabled}
            sx={{
              backgroundColor: 'success.main',
              '&:hover': {
                backgroundColor: 'success.dark',
              },
              '&:disabled': {
                backgroundColor: 'action.disabledBackground',
              },
            }}
          >
            {submitting ? (
              <>
                <CircularProgress size={18} sx={{ mr: 1, color: 'inherit' }} />
                Preparing...
              </>
            ) : (
              'Start Prep'
            )}
          </Button>
        </DialogActions>
      </Dialog>

      <Menu
        anchorEl={menuTarget?.anchorEl ?? null}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        onClose={() => setMenuTarget(null)}
        open={open && menuTarget !== null}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        <MenuItem
          onClick={() => {
            if (!menuTarget) return
            const target = menuTarget.record
            setMenuTarget(null)
            setRemoveTarget(target)
          }}
          sx={{ color: 'error.main' }}
        >
          Remove record...
        </MenuItem>
      </Menu>

      {open && activeRemoveRecord ? (
        <RemoveRecordDialog
          beforeChange={async () => {}}
          key={`${activeRemoveRecord.envelope_id}:${activeRemoveRecord.target_id}`}
          onChanged={refreshPreview}
          onClose={() => setRemoveTarget(null)}
          open
          record={activeRemoveRecord}
          recordLabel={activeRemoveRecord.label}
        />
      ) : null}
    </>
  );
}

export default PrepScopeConfirmationDialog
