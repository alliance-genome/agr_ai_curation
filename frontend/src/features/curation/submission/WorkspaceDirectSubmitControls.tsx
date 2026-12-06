import CheckCircleOutlineRoundedIcon from '@mui/icons-material/CheckCircleOutlineRounded'
import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import ReplayRoundedIcon from '@mui/icons-material/ReplayRounded'
import ScheduleRoundedIcon from '@mui/icons-material/ScheduleRounded'
import SendRoundedIcon from '@mui/icons-material/SendRounded'
import {
  Box,
  Button,
  CircularProgress,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { alpha, useTheme } from '@mui/material/styles'

import type {
  CurationCandidate,
  CurationReviewSession,
  CurationSubmissionRecord,
} from '@/features/curation/types'

export const TOPIC_ENTITY_TAG_ADAPTER_KEY = 'topic_entity_tag'

export function supportsDirectSubmission(
  session: CurationReviewSession,
  submissionHistory?: CurationSubmissionRecord[],
): boolean {
  if (session.adapter.adapter_key === TOPIC_ENTITY_TAG_ADAPTER_KEY) {
    return true
  }

  const metadata = session.adapter.metadata
  if (metadata && typeof metadata === 'object') {
    if (metadata.direct_submit_enabled === true) {
      return true
    }
    const targetKeys = metadata.direct_submit_target_keys
    if (Array.isArray(targetKeys) && targetKeys.length > 0) {
      return true
    }
  }

  return getLatestDirectSubmission(session, submissionHistory) !== null
}

export function getLatestDirectSubmission(
  session: CurationReviewSession,
  submissionHistory?: CurationSubmissionRecord[],
): CurationSubmissionRecord | null {
  if (session.latest_submission?.mode === 'direct_submit') {
    return session.latest_submission
  }
  if (submissionHistory && submissionHistory.length > 0) {
    return submissionHistory.find((record) => record.mode === 'direct_submit') ?? null
  }
  return null
}

export function formatSubmissionOutcomeLabel(outcome: unknown): string | null {
  if (typeof outcome !== 'string') {
    return null
  }
  const normalized = outcome.trim().toLowerCase()
  if (normalized === 'created') {
    return 'Created'
  }
  if (normalized === 'updated') {
    return 'Updated'
  }
  if (normalized === 'unchanged') {
    return 'Unchanged'
  }
  if (normalized.length > 0) {
    return normalized.charAt(0).toUpperCase() + normalized.slice(1)
  }
  return null
}

export function formatSubmissionExternalReference(
  submission: CurationSubmissionRecord,
): string | null {
  const ref = submission.external_reference?.trim()
  if (!ref) {
    return null
  }
  const isTopicTag =
    submission.adapter_key === TOPIC_ENTITY_TAG_ADAPTER_KEY
    || submission.submission_state?.topic_entity_tag_id !== undefined
  return isTopicTag ? `Tag #${ref}` : ref
}

export function formatSubmissionTimestamp(isoValue?: string | null): string | null {
  if (!isoValue) {
    return null
  }
  const parsed = Date.parse(isoValue)
  if (Number.isNaN(parsed)) {
    return isoValue
  }
  return new Date(parsed).toLocaleString(undefined, {
    dateStyle: 'medium',
    timeStyle: 'short',
  })
}

export function hasEditsSinceSubmission(
  candidates: CurationCandidate[],
  submission: CurationSubmissionRecord,
  hasUnsavedChanges: boolean,
): boolean {
  if (hasUnsavedChanges) {
    return true
  }

  const submittedTimestamp = Date.parse(submission.completed_at ?? submission.requested_at)
  if (Number.isNaN(submittedTimestamp)) {
    return false
  }

  return candidates.some((candidate) => {
    const candidateUpdated = Date.parse(candidate.updated_at)
    return !Number.isNaN(candidateUpdated) && candidateUpdated > submittedTimestamp
  })
}

export interface SubmissionReceiptPresentation {
  tone: 'success' | 'warning' | 'error'
  label: string
  referenceText: string | null
  tooltipLines: string[]
}

export function buildSubmissionReceiptPresentation(
  submission: CurationSubmissionRecord,
): SubmissionReceiptPresentation | null {
  if (submission.mode !== 'direct_submit') {
    return null
  }

  const timestamp = formatSubmissionTimestamp(submission.completed_at ?? submission.requested_at)
  const outcome = formatSubmissionOutcomeLabel(submission.submission_state?.outcome)
  const referenceText = formatSubmissionExternalReference(submission)

  if (submission.status === 'accepted' || submission.status === 'queued') {
    const tooltipLines: string[] = []
    if (outcome) {
      tooltipLines.push(`Outcome: ${outcome}`)
    }
    if (referenceText) {
      tooltipLines.push(`Receipt: ${referenceText}`)
    }
    if (timestamp) {
      tooltipLines.push(`Recorded: ${timestamp}`)
    }
    if (submission.response_message) {
      tooltipLines.push(submission.response_message)
    }
    return {
      tone: 'success',
      label: 'Submitted',
      referenceText,
      tooltipLines: tooltipLines.length > 0 ? tooltipLines : ['Submission accepted.'],
    }
  }

  if (submission.status === 'pending') {
    const tooltipLines: string[] = [
      submission.response_message
        ?? 'Downstream confirmation is still pending. Retry to reconcile safely.',
    ]
    if (timestamp) {
      tooltipLines.push(`Attempted: ${timestamp}`)
    }
    return {
      tone: 'warning',
      label: 'Submission pending confirmation',
      referenceText: null,
      tooltipLines,
    }
  }

  if (
    submission.status === 'failed'
    || submission.status === 'validation_errors'
    || submission.status === 'conflict'
    || submission.status === 'manual_review_required'
  ) {
    const labelByStatus: Record<string, string> = {
      failed: 'Submission failed',
      validation_errors: 'Submission blocked',
      conflict: 'Submission conflict',
      manual_review_required: 'Manual review required',
    }
    const tooltipLines: string[] = []
    if (submission.response_message) {
      tooltipLines.push(submission.response_message)
    } else if (submission.validation_errors.length > 0) {
      tooltipLines.push(submission.validation_errors[0])
    }
    if (timestamp) {
      tooltipLines.push(`Attempted: ${timestamp}`)
    }
    return {
      tone: 'error',
      label: labelByStatus[submission.status] ?? 'Submission failed',
      referenceText: null,
      tooltipLines: tooltipLines.length > 0 ? tooltipLines : ['Direct submission did not succeed.'],
    }
  }

  return null
}

export interface WorkspaceDirectSubmitControlsProps {
  session: CurationReviewSession
  candidates: CurationCandidate[]
  submissionHistory?: CurationSubmissionRecord[]
  hasUnsavedChanges?: boolean
  disabled?: boolean
  retrying?: boolean
  onOpenSubmit: () => void
  onRetryPending: (submission: CurationSubmissionRecord) => void
}

export default function WorkspaceDirectSubmitControls({
  session,
  candidates,
  submissionHistory,
  hasUnsavedChanges = false,
  disabled = false,
  retrying = false,
  onOpenSubmit,
  onRetryPending,
}: WorkspaceDirectSubmitControlsProps) {
  const theme = useTheme()

  if (!supportsDirectSubmission(session, submissionHistory)) {
    return null
  }

  const latestSubmission = getLatestDirectSubmission(session, submissionHistory)
  const receipt = latestSubmission ? buildSubmissionReceiptPresentation(latestSubmission) : null
  const isPending = latestSubmission?.status === 'pending'
  const isRetryableError = Boolean(
    latestSubmission
      && (
        latestSubmission.status === 'failed'
        || latestSubmission.status === 'validation_errors'
        || latestSubmission.status === 'conflict'
      ),
  )
  const isAccepted = Boolean(
    latestSubmission
      && (latestSubmission.status === 'accepted' || latestSubmission.status === 'queued'),
  )
  const editedAfterSubmit = Boolean(
    latestSubmission
      && isAccepted
      && hasEditsSinceSubmission(candidates, latestSubmission, hasUnsavedChanges),
  )

  const buttonLabel = isPending
    ? (retrying ? 'Retrying…' : 'Retry submission')
    : isRetryableError
      ? 'Retry submission'
      : isAccepted
        ? 'Update submission'
        : session.adapter.adapter_key === TOPIC_ENTITY_TAG_ADAPTER_KEY
          ? 'Submit tag'
          : 'Submit'

  const buttonVariant: 'contained' | 'outlined' =
    isAccepted && !editedAfterSubmit ? 'outlined' : 'contained'
  const buttonColor: 'primary' | 'warning' = isPending ? 'warning' : 'primary'

  const receiptColor = receipt
    ? receipt.tone === 'success'
      ? theme.palette.success.main
      : receipt.tone === 'warning'
        ? theme.palette.warning.main
        : theme.palette.error.main
    : theme.palette.text.secondary

  return (
    <Stack
      direction="row"
      spacing={0.75}
      useFlexGap
      sx={{ alignItems: 'center', flexWrap: 'wrap', flexShrink: 0 }}
    >
      {receipt ? (
        <Tooltip
          arrow
          title={(
            <Stack spacing={0.25} sx={{ py: 0.25 }}>
              {receipt.tooltipLines.map((line, index) => (
                <Typography key={`${index}-${line}`} sx={{ fontSize: '0.75rem', lineHeight: 1.35 }}>
                  {line}
                </Typography>
              ))}
            </Stack>
          )}
        >
          <Box
            aria-label={[
              receipt.label,
              receipt.referenceText,
              receipt.tooltipLines[0],
            ].filter(Boolean).join('. ')}
            data-submission-status={latestSubmission?.status}
            data-testid="workspace-submission-receipt"
            role="status"
            sx={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 0.625,
              height: 26,
              px: 1,
              borderRadius: '999px',
              border: `1px solid ${alpha(receiptColor, theme.palette.mode === 'dark' ? 0.45 : 0.35)}`,
              backgroundColor: alpha(receiptColor, theme.palette.mode === 'dark' ? 0.16 : 0.08),
              color: theme.palette.mode === 'dark' ? theme.palette[receipt.tone].light : theme.palette[receipt.tone].dark,
              fontSize: '0.6875rem',
              fontWeight: 500,
              lineHeight: 1.2,
              whiteSpace: 'nowrap',
              cursor: 'default',
              flexShrink: 0,
              '&:focus-visible': {
                outline: `2px solid ${theme.palette.primary.main}`,
                outlineOffset: 2,
              },
            }}
            tabIndex={0}
          >
            {receipt.tone === 'success' ? (
              <CheckCircleOutlineRoundedIcon sx={{ fontSize: 13, color: receiptColor, flexShrink: 0 }} />
            ) : receipt.tone === 'warning' ? (
              <ScheduleRoundedIcon sx={{ fontSize: 13, color: receiptColor, flexShrink: 0 }} />
            ) : (
              <ErrorOutlineRoundedIcon sx={{ fontSize: 13, color: receiptColor, flexShrink: 0 }} />
            )}
            <span>{receipt.label}</span>
            {receipt.referenceText ? (
              <>
                <Box aria-hidden component="span" sx={{ opacity: 0.55 }}>·</Box>
                <Box
                  component="span"
                  sx={{
                    fontFamily: '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
                    fontSize: '0.6875rem',
                    fontWeight: 600,
                  }}
                >
                  {receipt.referenceText}
                </Box>
              </>
            ) : null}
          </Box>
        </Tooltip>
      ) : null}

      <Button
        color={buttonColor}
        data-testid="workspace-direct-submit-button"
        disabled={disabled || retrying}
        onClick={() => {
          if (isPending && latestSubmission) {
            onRetryPending(latestSubmission)
          } else {
            onOpenSubmit()
          }
        }}
        size="small"
        startIcon={
          retrying ? (
            <CircularProgress color="inherit" size={13} />
          ) : isPending || isRetryableError ? (
            <ReplayRoundedIcon sx={{ fontSize: 14 }} />
          ) : (
            <SendRoundedIcon sx={{ fontSize: 14 }} />
          )
        }
        sx={buttonVariant === 'outlined' ? {
          height: 30,
          px: 1.25,
          borderRadius: '6px',
          borderColor: theme.palette.divider,
          backgroundColor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.common.white, 0.05)
            : theme.palette.background.paper,
          color: theme.palette.text.primary,
          boxShadow: theme.palette.mode === 'dark'
            ? '0 1px 2px rgba(0, 0, 0, 0.35)'
            : '0 1px 2px rgba(15, 23, 42, 0.08)',
          fontSize: '0.75rem',
          fontWeight: 500,
          letterSpacing: 0,
          minWidth: 0,
          textTransform: 'none',
          whiteSpace: 'nowrap',
          '&:hover': {
            backgroundColor: theme.palette.action.hover,
            borderColor: alpha(theme.palette.primary.main, 0.45),
          },
        } : {
          height: 30,
          px: 1.375,
          borderRadius: '6px',
          fontSize: '0.75rem',
          fontWeight: 500,
          letterSpacing: 0,
          minWidth: 0,
          textTransform: 'none',
          whiteSpace: 'nowrap',
          boxShadow: theme.palette.mode === 'dark'
            ? `0 1px 3px ${alpha(theme.palette[buttonColor].main, 0.4)}`
            : `0 1px 2px ${alpha(theme.palette[buttonColor].main, 0.25)}`,
        }}
        variant={buttonVariant}
      >
        {buttonLabel}
      </Button>
    </Stack>
  )
}
