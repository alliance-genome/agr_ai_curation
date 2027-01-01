import { useMemo, useState } from 'react'
import CheckCircleOutlineRoundedIcon from '@mui/icons-material/CheckCircleOutlineRounded'
import DownloadRoundedIcon from '@mui/icons-material/DownloadRounded'
import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import ExpandMoreRoundedIcon from '@mui/icons-material/ExpandMoreRounded'
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined'
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import AuthoritativeReviewAndCurateButton from '@/features/curation/components/AuthoritativeReviewAndCurateButton'
import SetAsideRecordsDialog from '@/features/curation/setAside/SetAsideRecordsDialog'
import {
  type FlowSetAsideSummary,
  type SetAsidePlacement,
  isLeftOutSomewhere,
  recordCountText,
  setAsideFinishedLabel,
  setAsidePlacement,
} from '@/features/curation/setAside/setAsideSummary'

export type FlowEvidenceExportFormat = 'csv' | 'tsv' | 'json'

export interface FlowRunCompletionSummary {
  adapterKeys: string[]
  documentId: string | null
  extractionResultIds: string[]
  extractionResultRefs: Array<Record<string, unknown>>
  failureReason: string | null
  flowId: string | null
  flowName: string
  flowRunId: string
  originSessionId: string | null
  pendingReviewResultRef: string | null
  reviewSessionIds: string[]
  status: string
  totalEvidenceRecords: number
  /** Records the run's review set aside; null when it set none aside. */
  setAside: FlowSetAsideSummary | null
}

interface FlowRunCompletionCardProps {
  run: FlowRunCompletionSummary
}

const EXPORT_FORMAT_OPTIONS: Array<{
  description: string
  format: FlowEvidenceExportFormat
  label: string
}> = [
  {
    format: 'csv',
    label: 'Download CSV',
    description: 'Spreadsheet-friendly comma-separated rows.',
  },
  {
    format: 'tsv',
    label: 'Download TSV',
    description: 'Tab-delimited rows for pipeline-friendly copy/paste.',
  },
  {
    format: 'json',
    label: 'Download JSON',
    description: 'Canonical structured evidence payload.',
  },
]

function parseAttachmentFilename(headerValue: string | null): string {
  if (!headerValue) {
    throw new Error('Download response is missing Content-Disposition header.')
  }

  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1])
    } catch {
      return utf8Match[1]
    }
  }

  const quotedMatch = /filename="([^"]+)"/i.exec(headerValue)
  if (quotedMatch?.[1]) {
    return quotedMatch[1]
  }

  const plainMatch = /filename=([^;]+)/i.exec(headerValue)
  if (plainMatch?.[1]) {
    return plainMatch[1].trim()
  }

  throw new Error('Could not parse attachment filename from download response.')
}

const REVIEW_STOP_REASON_COPY: Record<string, string> = {
  reviewer_stalled: 'Validation review paused because the reviewer stalled before finishing.',
  review_pending: 'Validation review paused while awaiting review.',
  reviewer_turns_exhausted: 'Validation review reached its maximum number of review steps before finishing.',
  followup_rounds_exhausted: 'Validation review reached its maximum number of follow-up rounds before finishing.',
  followup_turns_exhausted: 'Targeted extraction follow-up reached its turn limit before finishing.',
  repeated_tool_call_limit: 'Validation review paused after repeating the same unsuccessful review action.',
  expired: 'Validation review timed out before finishing.',
  cancelled: 'Validation review was stopped before finishing.',
  interrupted: 'Validation review was interrupted before finishing.',
  retired: 'Validation review stopped because this review was retired.',
  superseded: 'Validation review stopped because a newer review superseded it.',
  unsupported_exact_context_admission: 'Validation review could not continue because the required context could not be prepared.',
  flow_step_already_submitted: 'This flow step was already submitted.',
}

function formatFlowFailureReason(failureReason: string | null): string {
  const trimmed = failureReason?.trim()
  if (!trimmed) {
    return 'This flow run did not complete successfully.'
  }
  if (Object.hasOwn(REVIEW_STOP_REASON_COPY, trimmed)) {
    return REVIEW_STOP_REASON_COPY[trimmed]
  }
  if (/^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$/.test(trimmed)) {
    const readable = trimmed.replaceAll('_', ' ')
    return `${readable.charAt(0).toUpperCase()}${readable.slice(1)}.`
  }
  return trimmed
}

function setAsideNoticeDetail(placement: SetAsidePlacement, count: number): string {
  const one = count === 1
  if (isLeftOutSomewhere(placement)) {
    return one ? 'The AI review wants a person to look at it.' : 'The AI review wants a person to look at them.'
  }
  if (placement === 'included') {
    return one ? 'It is in your file, marked "set aside".' : 'They are in your file, marked "set aside".'
  }
  return one
    ? 'It waits for a curator\'s decision in Review & Curate.'
    : 'They wait for a curator\'s decision in Review & Curate.'
}

function hasCompleteFlowBootstrapScope(run: FlowRunCompletionSummary): boolean {
  const adapterKeys = [...new Set(run.adapterKeys.map((value) => value.trim()).filter(Boolean))]
  const extractionResultIds = new Set(
    run.extractionResultIds.map((value) => value.trim()).filter(Boolean),
  )

  if (
    !run.documentId?.trim()
    || !run.flowRunId.trim()
    || !run.originSessionId?.trim()
    || adapterKeys.length !== 1
    || extractionResultIds.size === 0
    || run.extractionResultRefs.length === 0
  ) {
    return false
  }

  const [adapterKey] = adapterKeys
  return run.extractionResultRefs.every((ref) => {
    const extractionResultId = typeof ref.extraction_result_id === 'string'
      ? ref.extraction_result_id.trim()
      : ''
    const resultRef = typeof ref.result_ref === 'string' ? ref.result_ref.trim() : ''
    const refAdapterKey = typeof ref.adapter_key === 'string' ? ref.adapter_key.trim() : ''
    const candidateCount = typeof ref.candidate_count === 'number'
      ? ref.candidate_count
      : Number.NaN

    return extractionResultIds.has(extractionResultId)
      && resultRef === `extraction-result:${extractionResultId}`
      && refAdapterKey === adapterKey
      && Number.isFinite(candidateCount)
      && candidateCount > 0
  })
}

export default function FlowRunCompletionCard({ run }: FlowRunCompletionCardProps) {
  const theme = useTheme()
  const [menuAnchorEl, setMenuAnchorEl] = useState<HTMLElement | null>(null)
  const [isDownloading, setIsDownloading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [setAsideViewerOpen, setSetAsideViewerOpen] = useState(false)
  const setAside = run.status === 'completed' ? run.setAside : null
  const setAsidePlacementValue = setAside ? setAsidePlacement(setAside) : null
  const setAsideLeftOut = setAsidePlacementValue !== null && isLeftOutSomewhere(setAsidePlacementValue)
  const setAsideTone = setAsideLeftOut ? theme.palette.warning.main : theme.palette.info.main

  const exportReady = run.status === 'completed' && run.totalEvidenceRecords > 0
  const hasAuthoritativeReviewSession = run.reviewSessionIds.length > 0
  const reviewStopped = ['review_pending', 'review_exhausted', 'interrupted'].includes(run.status)
  const hasSavedReviewSource = (reviewStopped || run.status === 'failed')
    && run.extractionResultIds.length === 1
    && run.extractionResultRefs.length === 1
    && run.pendingReviewResultRef === run.extractionResultRefs[0].result_ref
  const canBootstrapReviewSession = (run.status === 'completed' || hasSavedReviewSource)
    && !hasAuthoritativeReviewSession
    && hasCompleteFlowBootstrapScope(run)
  const reviewReady = canBootstrapReviewSession || (run.status === 'completed' && hasAuthoritativeReviewSession)
  const statusColor = run.status === 'completed'
    ? theme.palette.success.main
    : reviewStopped ? theme.palette.warning.main : theme.palette.error.main
  const statusChip = useMemo(() => {
    if (run.status === 'completed') {
      return {
        color: statusColor,
        icon: <CheckCircleOutlineRoundedIcon sx={{ fontSize: '1rem' }} />,
        label: 'Completed',
      }
    }

    return {
      color: statusColor,
      icon: <ErrorOutlineRoundedIcon sx={{ fontSize: '1rem' }} />,
      label: run.status === 'review_pending' ? 'Review pending'
        : run.status === 'review_exhausted' ? 'Review limit reached'
        : run.status === 'interrupted' ? 'Interrupted' : 'Failed',
    }
  }, [run.status, statusColor])

  const handleOpenMenu = (event: React.MouseEvent<HTMLElement>) => {
    setError(null)
    setMenuAnchorEl(event.currentTarget)
  }

  const handleCloseMenu = () => {
    setMenuAnchorEl(null)
  }

  const handleDownload = async (format: FlowEvidenceExportFormat) => {
    setIsDownloading(true)
    setError(null)
    handleCloseMenu()

    try {
      const response = await fetch(
        `/api/flows/runs/${encodeURIComponent(run.flowRunId)}/evidence/export?format=${format}`,
        {
          credentials: 'include',
        },
      )

      if (!response.ok) {
        const errorPayload = await response.json().catch(() => null)
        throw new Error(
          errorPayload?.detail || `Failed to export evidence (${response.status})`,
        )
      }

      const filename = parseAttachmentFilename(response.headers.get('Content-Disposition'))
      const blob = await response.blob()
      const objectUrl = window.URL.createObjectURL(blob)
      const link = document.createElement('a')

      try {
        link.href = objectUrl
        link.download = filename
        document.body.appendChild(link)
        link.click()
      } finally {
        window.URL.revokeObjectURL(objectUrl)
        if (document.body.contains(link)) {
          document.body.removeChild(link)
        }
      }
    } catch (downloadError) {
      setError(
        downloadError instanceof Error
          ? downloadError.message
          : 'Failed to export evidence.',
      )
    } finally {
      setIsDownloading(false)
    }
  }

  return (
    <Box
      sx={{
        mb: 2,
        border: `1px solid ${alpha(statusColor, 0.24)}`,
        borderRadius: '8px',
        padding: '12px',
        background: `linear-gradient(180deg, ${alpha(statusColor, 0.12)}, ${alpha(theme.palette.background.paper, 0.72)})`,
      }}
    >
      <Stack
        direction="column"
        spacing={1.25}
        sx={{
          minWidth: 0,
        }}>
        <Box sx={{ minWidth: 0 }}>
          <Stack
            direction="row"
            spacing={1}
            useFlexGap
            sx={{
              alignItems: "center",
              flexWrap: "wrap",
              mb: 1
            }}>
            <Typography
              variant="subtitle2"
              sx={{ color: theme.palette.text.primary, fontWeight: 600 }}
            >
              Latest flow run
            </Typography>
            <Chip
              icon={statusChip.icon}
              label={statusChip.label}
              size="small"
              sx={{
                maxWidth: '100%',
                backgroundColor: alpha(statusChip.color, 0.14),
                color: statusChip.color,
                border: `1px solid ${alpha(statusChip.color, 0.2)}`,
                '& .MuiChip-icon': {
                  color: statusChip.color,
                },
              }}
            />
          </Stack>

          <Typography
            variant="body2"
            sx={{ color: theme.palette.text.primary, fontWeight: 500, overflowWrap: 'anywhere' }}
          >
            {run.flowName}
          </Typography>
          <Typography
            variant="caption"
            sx={{
              color: theme.palette.text.secondary,
              display: 'block',
              mt: 0.25,
              wordBreak: 'break-all',
            }}
          >
            Run ID: {run.flowRunId}
          </Typography>
          <Typography
            variant="caption"
            sx={{ color: theme.palette.text.secondary, display: 'block', mt: 0.5, overflowWrap: 'anywhere' }}
          >
            {run.status === 'completed'
              ? `${run.totalEvidenceRecords} evidence record${run.totalEvidenceRecords === 1 ? '' : 's'} ready from the latest completed run.${setAside ? ` The review set aside ${recordCountText(setAside.count)}.` : ''}`
              : formatFlowFailureReason(run.failureReason)}
          </Typography>
        </Box>

        <Stack
          direction="row"
          spacing={1}
          useFlexGap
          sx={{
            alignItems: "center",
            flexWrap: "wrap",
          }}>
          <AuthoritativeReviewAndCurateButton
            authoritativeReviewSessionIds={run.reviewSessionIds}
            allowBootstrapWithoutSession={canBootstrapReviewSession}
            disabledReason="This run does not include complete, unambiguous extraction scope."
            documentId={run.documentId}
            flowRunId={run.flowRunId}
            originSessionId={run.originSessionId}
            adapterKeys={run.adapterKeys}
            disabled={!reviewReady}
            size="small"
            variant="outlined"
            color="primary"
            label={reviewReady && hasSavedReviewSource ? 'Review saved extraction' : 'Review & Curate'}
            sx={{
              whiteSpace: 'normal',
              textAlign: 'left',
              maxWidth: '100%',
              borderColor: alpha(theme.palette.success.main, 0.5),
              color: theme.palette.success.main,
              '&:hover': {
                borderColor: theme.palette.success.main,
                backgroundColor: alpha(theme.palette.success.main, 0.12),
              },
              '&:disabled': {
                borderColor: alpha(theme.palette.action.disabled, 0.4),
                color: theme.palette.action.disabled,
              },
            }}
          />

          <Button
            variant="contained"
            size="small"
            onClick={handleOpenMenu}
            disabled={!exportReady || isDownloading}
            startIcon={
              isDownloading
                ? <CircularProgress size={14} sx={{ color: 'inherit' }} />
                : <DownloadRoundedIcon />
            }
            endIcon={!isDownloading ? <ExpandMoreRoundedIcon /> : undefined}
            sx={{
              minWidth: 'auto',
              px: 1.5,
              py: 0.75,
              textTransform: 'none',
              fontSize: '0.75rem',
              fontWeight: 600,
              boxShadow: 'none',
              backgroundColor: theme.palette.primary.main,
              whiteSpace: 'nowrap',
              '&:hover': {
                backgroundColor: theme.palette.primary.dark,
                boxShadow: `0 2px 8px ${alpha(theme.palette.primary.main, 0.28)}`,
              },
              '&:disabled': {
                backgroundColor: theme.palette.action.disabledBackground,
                color: theme.palette.action.disabled,
              },
            }}
          >
            Export Evidence
          </Button>
        </Stack>
      </Stack>

      {setAside && setAsidePlacementValue && (
        <Box
          component="section"
          aria-label="Records set aside by the review"
          sx={{
            mt: 1.5,
            display: 'flex',
            alignItems: 'flex-start',
            gap: 1,
            p: 1.25,
            borderRadius: '6px',
            border: `1px solid ${alpha(setAsideTone, 0.4)}`,
            backgroundColor: alpha(setAsideTone, 0.08),
          }}
        >
          <InfoOutlinedIcon aria-hidden sx={{ color: setAsideTone, fontSize: '1.1rem', mt: '2px' }} />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="body2" sx={{ color: theme.palette.text.primary, fontWeight: setAsideLeftOut ? 600 : 500 }}>
              {setAsideFinishedLabel(setAside)}
            </Typography>
            <Typography variant="caption" sx={{ color: theme.palette.text.secondary, display: 'block' }}>
              {setAsideNoticeDetail(setAsidePlacementValue, setAside.count)}
            </Typography>
          </Box>
          {run.documentId && (
            <Button
              size="small"
              variant={setAsideLeftOut ? 'outlined' : 'text'}
              color={setAsideLeftOut ? 'warning' : 'primary'}
              aria-label={setAside.count === 1 ? 'View set-aside record' : 'View set-aside records'}
              onClick={() => setSetAsideViewerOpen(true)}
              sx={{ textTransform: 'none', fontWeight: 600, flexShrink: 0 }}
            >
              View
            </Button>
          )}
        </Box>
      )}

      {setAside && run.documentId && (
        <SetAsideRecordsDialog
          open={setAsideViewerOpen}
          onClose={() => setSetAsideViewerOpen(false)}
          flowName={run.flowName}
          papers={[{
            documentId: run.documentId,
            flowRunId: run.flowRunId,
            title: null,
            count: setAside.count,
            placement: setAsidePlacement(setAside),
          }]}
        />
      )}

      {!reviewReady && !hasAuthoritativeReviewSession && (
        <Alert
          severity="info"
          sx={{
            mt: 1.5,
            backgroundColor: alpha(theme.palette.success.main, 0.08),
            color: theme.palette.text.primary,
            '& .MuiAlert-icon': {
              color: theme.palette.success.main,
            },
          }}
        >
          This run does not include the complete, unambiguous extraction scope required to prepare a curation workspace.
        </Alert>
      )}

      {!exportReady && run.status === 'completed' && (
        <Alert
          severity="info"
          sx={{
            mt: 1.5,
            backgroundColor: alpha(theme.palette.info.main, 0.08),
            color: theme.palette.text.primary,
          }}
        >
          This run finished without persisted evidence records to export.
        </Alert>
      )}

      {error && (
        <Alert
          severity="error"
          sx={{
            mt: 1.5,
            backgroundColor: alpha(theme.palette.error.main, 0.12),
            color: theme.palette.text.primary,
          }}
        >
          {error}
        </Alert>
      )}

      <Menu
        anchorEl={menuAnchorEl}
        open={Boolean(menuAnchorEl)}
        onClose={handleCloseMenu}
        slotProps={{
          paper: { sx: {
            backgroundColor: theme.palette.background.paper,
            border: `1px solid ${theme.palette.divider}`,
            minWidth: 220,
          } },
        }}
      >
        {EXPORT_FORMAT_OPTIONS.map((option) => (
          <MenuItem
            key={option.format}
            onClick={() => void handleDownload(option.format)}
            sx={{
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'flex-start',
              gap: 0.25,
            }}
          >
            <Typography variant="body2">{option.label}</Typography>
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {option.description}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </Box>
  );
}
