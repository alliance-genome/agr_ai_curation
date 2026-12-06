import { useEffect, useMemo, useRef, useState } from 'react'

import CheckCircleOutlineRoundedIcon from '@mui/icons-material/CheckCircleOutlineRounded'
import DownloadRoundedIcon from '@mui/icons-material/DownloadRounded'
import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded'
import ExpandLessRoundedIcon from '@mui/icons-material/ExpandLessRounded'
import ExpandMoreRoundedIcon from '@mui/icons-material/ExpandMoreRounded'
import PreviewRoundedIcon from '@mui/icons-material/PreviewRounded'
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded'
import ReplayRoundedIcon from '@mui/icons-material/ReplayRounded'
import SendRoundedIcon from '@mui/icons-material/SendRounded'
import VerifiedUserOutlinedIcon from '@mui/icons-material/VerifiedUserOutlined'
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Paper,
  Stack,
  Typography,
} from '@mui/material'
import { alpha } from '@mui/material/styles'

import { downloadFile } from './downloadFile'
import {
  formatSubmissionExternalReference,
  formatSubmissionOutcomeLabel,
  formatSubmissionTimestamp,
} from './WorkspaceDirectSubmitControls'
import { fetchSubmissionPreview } from '@/features/curation/services/curationWorkspaceService'
import type {
  CurationCandidate,
  CurationCandidateSubmissionReadiness,
  CurationReviewSession,
  CurationSubmissionPreviewResponse,
  CurationSubmissionReadinessBlocker,
  CurationSubmissionRecord,
  SubmissionMode,
} from '@/features/curation/types'

const EMPTY_EXPECTED_ENVELOPE_REVISIONS: Record<string, number> = {}

const MODE_COPY: Record<
  SubmissionMode,
  {
    description: string
    footerLabel: string
    title: string
  }
> = {
  preview: {
    title: 'Preview payload',
    description: 'Inspect the assembled submission payload without side effects.',
    footerLabel: 'Refresh preview',
  },
  export: {
    title: 'Export bundle',
    description: 'Inspect the assembled export payload. Download stays disabled until an adapter-owned exporter is configured.',
    footerLabel: 'Download bundle',
  },
  direct_submit: {
    title: 'Submission payload',
    description: 'Review final pre-flight checks before sending this session to the downstream target.',
    footerLabel: 'Submit',
  },
}

interface SubmissionPreviewDialogProps {
  open: boolean
  session: CurationReviewSession
  candidates: CurationCandidate[]
  onClose: () => void
  onSubmit?: (
    response: CurationSubmissionPreviewResponse,
  ) => Promise<CurationSubmissionRecord | void> | CurationSubmissionRecord | void
  onRetry?: (
    submission: CurationSubmissionRecord,
  ) => Promise<CurationSubmissionRecord | void> | CurationSubmissionRecord | void
  expectedEnvelopeRevisions?: Record<string, number>
  initialMode?: SubmissionMode
  destinationLabel?: string | null
}

interface DirectSubmitTopicTagItem {
  topic: string | null
  modAbbreviation: string | null
  negated: boolean | null
  note: string | null
}

interface DirectSubmitTopicTagSummary {
  referenceCurie: string | null
  tags: DirectSubmitTopicTagItem[]
  inCorpus: boolean | null
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function optionalTrimmedString(value: unknown): string | null {
  if (typeof value !== 'string') {
    return null
  }
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

function extractDirectSubmitTopicTagSummary(
  response: CurationSubmissionPreviewResponse | null,
  session: CurationReviewSession,
): DirectSubmitTopicTagSummary | null {
  const submission = response?.submission
  const payloadJson = submission?.payload?.payload_json
  if (!submission || !isPlainRecord(payloadJson)) {
    return null
  }

  const rawTags = payloadJson.tags
  const isTopicTagPayload =
    Array.isArray(rawTags) && 'reference_curie' in payloadJson
  if (!isTopicTagPayload) {
    return null
  }

  const referenceCurie =
    optionalTrimmedString(payloadJson.reference_curie)
    ?? optionalTrimmedString(submission.submission_state?.reference_curie)
    ?? optionalTrimmedString(session.document.reference_curie)

  const tags: DirectSubmitTopicTagItem[] = rawTags
    .filter(isPlainRecord)
    .map((item) => ({
      topic: optionalTrimmedString(item.topic),
      modAbbreviation: optionalTrimmedString(item.mod_abbreviation),
      negated: typeof item.negated === 'boolean' ? item.negated : null,
      note: optionalTrimmedString(item.note),
    }))

  const rawInCorpus = submission.submission_state?.in_corpus
  const inCorpus = typeof rawInCorpus === 'boolean' ? rawInCorpus : null

  return {
    referenceCurie,
    tags,
    inCorpus,
  }
}

function countBlockingValidationIssues(
  response: CurationSubmissionPreviewResponse | null,
): number {
  const counts = response?.session_validation?.summary.counts
  if (!counts) {
    return 0
  }

  return counts.ambiguous + counts.not_found + counts.invalid_format + counts.conflict + counts.unresolved
}

function formatValidationSummary(
  response: CurationSubmissionPreviewResponse | null,
): string | null {
  const counts = response?.session_validation?.summary.counts
  if (!counts) {
    return null
  }

  return [
    `${counts.invalid_format} invalid`,
    `${counts.ambiguous} ambiguous`,
    `${counts.not_found} unresolved`,
    `${counts.conflict} conflicting`,
    `${counts.unresolved} uncertain`,
  ].join(' • ')
}

function payloadPreview(response: CurationSubmissionPreviewResponse | null): string {
  const payload = response?.submission.payload
  if (!payload) {
    return 'No payload was returned for this request.'
  }

  if (payload.payload_text) {
    return payload.payload_text
  }

  if (payload.payload_json === null || payload.payload_json === undefined) {
    return 'No payload was returned for this request.'
  }

  return JSON.stringify(payload.payload_json, null, 2)
}

function parseSubmitError(error: unknown): { message: string; validationErrors: string[] } {
  if (error instanceof Error) {
    const rawValidationErrors = (error as { validationErrors?: unknown }).validationErrors
    const validationErrors = Array.isArray(rawValidationErrors)
      ? rawValidationErrors
          .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
          .map((item) => item.trim())
      : []
    return {
      message: error.message,
      validationErrors,
    }
  }
  if (error === null || error === undefined) {
    return { message: 'Unable to submit this curation session.', validationErrors: [] }
  }
  if (typeof error === 'string') {
    return { message: error, validationErrors: [] }
  }

  if (isPlainRecord(error)) {
    const rawDetail = isPlainRecord(error.detail) ? error.detail : error
    const rawValidationErrors = Array.isArray(rawDetail.validation_errors)
      ? rawDetail.validation_errors
          .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
          .map((item) => item.trim())
      : []
    if (rawValidationErrors.length > 0) {
      const detailMessage = optionalTrimmedString(rawDetail.message)
      return {
        message: detailMessage ?? rawValidationErrors[0],
        validationErrors: rawValidationErrors,
      }
    }
  }

  try {
    return {
      message: JSON.stringify(error) ?? String(error),
      validationErrors: [],
    }
  } catch {
    return { message: String(error), validationErrors: [] }
  }
}

function hasExpectedEnvelopeRevisions(expectedEnvelopeRevisions: Record<string, number>): boolean {
  return Object.keys(expectedEnvelopeRevisions).length > 0
}

function blockerAllowsCuratorOverride(
  blocker: CurationSubmissionReadinessBlocker,
): boolean {
  return blocker.details.curator_override?.allowed === true
}

function blockerPolicyLabels(blocker: CurationSubmissionReadinessBlocker): string[] {
  const labels: string[] = []
  const code = blocker.code ?? ''

  if (blocker.details.required === true) {
    labels.push('Required')
  }
  if (blocker.details.blocking === true) {
    labels.push('Blocking')
  }
  if (blocker.status === 'definition_state' || code.includes('definition_state')) {
    labels.push('Definition state')
  }
  if (
    blocker.status === 'missing_host_context'
    || code === 'domain_envelope.missing_export_context'
  ) {
    labels.push('Missing host context')
  }
  if (blocker.status === 'stale_revision' || code === 'domain_envelope.stale_revision') {
    labels.push('Revision mismatch')
  }
  if (code.includes('validation_finding') || typeof blocker.details.finding_id === 'string') {
    labels.push('Validation finding')
  }

  return labels
}

function readinessItemBlocksAction(item: CurationCandidateSubmissionReadiness): boolean {
  return !item.ready || item.blocking_reasons.length > 0 || item.blockers.length > 0
}

function BlockerList({
  blockers,
}: {
  blockers: CurationSubmissionReadinessBlocker[]
}) {
  if (blockers.length === 0) {
    return null
  }

  return (
    <Stack spacing={1} sx={{ mt: 1 }}>
      {blockers.map((blocker, index) => {
        const policyLabels = blockerPolicyLabels(blocker)
        const overrideAllowed = blockerAllowsCuratorOverride(blocker)
        const blockerKey = [
          blocker.envelope_id,
          blocker.object_id ?? 'session',
          blocker.field_path ?? 'object',
          blocker.code ?? index,
        ].join(':')

        return (
          <Box
            key={blockerKey}
            sx={(theme) => ({
              border: `1px solid ${theme.palette.divider}`,
              borderRadius: 1,
              p: 1.25,
              bgcolor: 'background.default',
            })}
          >
            <Stack spacing={0.75}>
              <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: 'wrap' }}>
                <Chip
                  label={blocker.object_id ? `Object ${blocker.object_id}` : 'Envelope-level'}
                  size="small"
                  variant="outlined"
                />
                {blocker.field_path ? (
                  <Chip
                    label={`Field ${blocker.field_path}`}
                    size="small"
                    variant="outlined"
                  />
                ) : null}
                <Chip
                  color="warning"
                  label={blocker.status}
                  size="small"
                  variant="outlined"
                />
                {policyLabels.map((label) => (
                  <Chip key={label} label={label} size="small" variant="outlined" />
                ))}
              </Stack>

              <Typography variant="body2">
                {blocker.message}
              </Typography>

              {blocker.code ? (
                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                  {blocker.code}
                </Typography>
              ) : null}

              {overrideAllowed ? (
                <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: 'wrap' }}>
                  <Chip
                    color="info"
                    label="Waiver allowed"
                    size="small"
                    variant="outlined"
                  />
                </Stack>
              ) : null}
            </Stack>
          </Box>
        )
      })}
    </Stack>
  )
}

function ErrorMessageList({
  message,
  items,
}: {
  message?: string | null
  items: string[]
}) {
  const uniqueItems = Array.from(new Set(items.map((item) => item.trim()).filter(Boolean)))
  if (uniqueItems.length === 0) {
    return message ? <Typography variant="body2">{message}</Typography> : null
  }
  if (uniqueItems.length === 1) {
    return <Typography variant="body2">{uniqueItems[0]}</Typography>
  }
  return (
    <Box component="ul" sx={{ m: 0, pl: 2.25 }}>
      {uniqueItems.map((item) => (
        <Box component="li" key={item} sx={{ mb: 0.25 }}>
          <Typography variant="body2">{item}</Typography>
        </Box>
      ))}
    </Box>
  )
}

function DirectSubmitSummaryCard({
  summary,
  preflightBlocked,
  readinessBlocked,
  destinationLabel,
}: {
  summary: DirectSubmitTopicTagSummary
  preflightBlocked: boolean
  readinessBlocked: boolean
  destinationLabel?: string | null
}) {
  const isBlocked = preflightBlocked || readinessBlocked
  const statusText = isBlocked
    ? 'Blocked'
    : summary.inCorpus === true
      ? 'In corpus · Ready'
      : 'Ready to submit'

  return (
    <Paper
      data-testid="direct-submit-summary-card"
      variant="outlined"
      sx={(theme) => ({
        p: 2,
        borderRadius: 1.5,
        backgroundColor: theme.palette.mode === 'dark'
          ? alpha(theme.palette.common.white, 0.02)
          : alpha(theme.palette.primary.main, 0.015),
      })}
    >
      <Stack spacing={1.5}>
        <Stack
          direction="row"
          spacing={1}
          sx={{ alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}
        >
          <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
            {destinationLabel ? `Submission summary (${destinationLabel})` : 'Submission summary'}
          </Typography>
          <Box
            role="status"
            sx={(theme) => {
              const tone = isBlocked ? 'warning' : 'success'
              const baseColor = theme.palette[tone].main
              return {
                display: 'inline-flex',
                alignItems: 'center',
                gap: 0.5,
                px: 1,
                py: 0.25,
                borderRadius: '999px',
                border: `1px solid ${alpha(baseColor, theme.palette.mode === 'dark' ? 0.45 : 0.35)}`,
                backgroundColor: alpha(baseColor, theme.palette.mode === 'dark' ? 0.16 : 0.08),
                color: theme.palette.mode === 'dark'
                  ? theme.palette[tone].light
                  : theme.palette[tone].dark,
                fontSize: '0.75rem',
                fontWeight: 500,
              }
            }}
          >
            {isBlocked ? (
              <ErrorOutlineRoundedIcon sx={{ fontSize: 14 }} />
            ) : (
              <CheckCircleOutlineRoundedIcon sx={{ fontSize: 14 }} />
            )}
            <span>{statusText}</span>
          </Box>
        </Stack>

        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: '1fr', sm: '140px 1fr' },
            rowGap: 0.875,
            columnGap: 2,
            alignItems: 'baseline',
          }}
        >
          <Typography variant="body2" sx={{ color: 'text.secondary', fontWeight: 500 }}>
            Reference CURIE
          </Typography>
          <Typography
            variant="body2"
            sx={{
              fontFamily: summary.referenceCurie
                ? '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace'
                : undefined,
              color: summary.referenceCurie ? 'text.primary' : 'warning.main',
              fontWeight: summary.referenceCurie ? 500 : 400,
            }}
          >
            {summary.referenceCurie ?? 'Not linked'}
          </Typography>

          {summary.tags.map((tag, index) => (
            <Box key={`${tag.topic ?? 'tag'}-${tag.modAbbreviation ?? index}-${index}`} sx={{ display: 'contents' }}>
              {summary.tags.length > 1 ? (
                <>
                  <Divider sx={{ gridColumn: '1 / -1', my: 0.5 }} />
                  <Typography
                    variant="caption"
                    sx={{ gridColumn: '1 / -1', color: 'text.secondary', fontWeight: 600 }}
                  >
                    Tag {index + 1}
                  </Typography>
                </>
              ) : null}

              <Typography variant="body2" sx={{ color: 'text.secondary', fontWeight: 500 }}>
                Topic
              </Typography>
              <Typography
                variant="body2"
                sx={{
                  fontFamily: '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
                  fontWeight: 500,
                }}
              >
                {tag.topic ?? '—'}
              </Typography>

              <Typography variant="body2" sx={{ color: 'text.secondary', fontWeight: 500 }}>
                MOD
              </Typography>
              <Typography
                variant="body2"
                sx={{
                  fontFamily: '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
                  fontWeight: 500,
                }}
              >
                {tag.modAbbreviation ?? '—'}
              </Typography>

              <Typography variant="body2" sx={{ color: 'text.secondary', fontWeight: 500 }}>
                Verdict
              </Typography>
              <Typography
                variant="body2"
                sx={{
                  fontWeight: 500,
                  color: tag.negated === true
                    ? 'warning.main'
                    : tag.negated === false
                      ? 'success.main'
                      : 'text.secondary',
                }}
              >
                {tag.negated === true
                  ? 'No data (negated)'
                  : tag.negated === false
                    ? 'Has data'
                    : '—'}
              </Typography>

              {tag.note ? (
                <>
                  <Typography variant="body2" sx={{ color: 'text.secondary', fontWeight: 500 }}>
                    Note
                  </Typography>
                  <Typography variant="body2" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                    {tag.note}
                  </Typography>
                </>
              ) : null}
            </Box>
          ))}
        </Box>

        <Divider />

        <Stack direction="row" spacing={0.75} sx={{ alignItems: 'center', color: 'text.secondary' }}>
          <VerifiedUserOutlinedIcon sx={{ fontSize: 16, flexShrink: 0 }} />
          <Typography variant="caption" sx={{ color: 'text.secondary' }}>
            {destinationLabel
              ? `Submitted under your authenticated ${destinationLabel} login.`
              : 'Submitted under your authenticated login.'}
          </Typography>
        </Stack>
      </Stack>
    </Paper>
  )
}

function SubmissionResultPanel({
  submission,
}: {
  submission: CurationSubmissionRecord
}) {
  const referenceText = formatSubmissionExternalReference(submission)
  const outcomeLabel = formatSubmissionOutcomeLabel(submission.submission_state?.outcome)
  const timestamp = formatSubmissionTimestamp(submission.completed_at ?? submission.requested_at)

  if (submission.status === 'accepted' || submission.status === 'queued') {
    return (
      <Alert data-testid="direct-submit-receipt-alert" severity="success">
        <AlertTitle>Submission accepted</AlertTitle>
        <Stack spacing={1}>
          <Typography variant="body2">
            {submission.response_message ?? 'Your submission was recorded successfully.'}
          </Typography>
          <Stack direction="row" spacing={0.75} useFlexGap sx={{ flexWrap: 'wrap', alignItems: 'center' }}>
            {referenceText ? (
              <Chip
                color="success"
                label={referenceText}
                size="small"
                sx={{
                  fontFamily: '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
                  fontWeight: 600,
                }}
                variant="outlined"
              />
            ) : null}
            {outcomeLabel ? (
              <Chip label={outcomeLabel} size="small" variant="outlined" />
            ) : null}
            {timestamp ? (
              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                {timestamp}
              </Typography>
            ) : null}
          </Stack>
        </Stack>
      </Alert>
    )
  }

  if (submission.status === 'pending') {
    return (
      <Alert data-testid="direct-submit-pending-alert" severity="warning">
        <AlertTitle>Submission pending confirmation</AlertTitle>
        <Typography variant="body2">
          {submission.response_message
            ?? 'The downstream service did not confirm this submission in time. Retry to reconcile safely without creating a duplicate.'}
        </Typography>
      </Alert>
    )
  }

  const titleByStatus: Record<string, string> = {
    conflict: 'Submission conflict',
    validation_errors: 'Submission blocked',
    failed: 'Submission failed',
    manual_review_required: 'Manual review required',
  }

  return (
    <Alert data-testid="direct-submit-error-alert" severity="error">
      <AlertTitle>{titleByStatus[submission.status] ?? 'Submission failed'}</AlertTitle>
      <ErrorMessageList
        items={submission.validation_errors}
        message={submission.response_message ?? 'The downstream target rejected this submission.'}
      />
    </Alert>
  )
}

export default function SubmissionPreviewDialog({
  open,
  session,
  candidates,
  expectedEnvelopeRevisions = EMPTY_EXPECTED_ENVELOPE_REVISIONS,
  initialMode = 'preview',
  destinationLabel = null,
  onClose,
  onSubmit,
  onRetry,
}: SubmissionPreviewDialogProps) {
  const dialogContextKey = `${session.session_id}:${initialMode}`
  const [modeOverride, setModeOverride] = useState<{
    key: string
    mode: SubmissionMode
  } | null>(null)
  const mode: SubmissionMode =
    modeOverride && modeOverride.key === dialogContextKey
      ? modeOverride.mode
      : initialMode
  const [response, setResponse] = useState<CurationSubmissionPreviewResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [errorValidationItems, setErrorValidationItems] = useState<string[]>([])
  const [refreshNonce, setRefreshNonce] = useState(0)
  const [submitting, setSubmitting] = useState(false)
  const [retrying, setRetrying] = useState(false)
  const [submissionResult, setSubmissionResult] = useState<CurationSubmissionRecord | null>(null)
  const [showRawPayload, setShowRawPayload] = useState(false)
  const mountedRef = useRef(true)
  const activeSessionIdRef = useRef(session.session_id)
  const submitInFlightRef = useRef(false)
  const retryInFlightRef = useRef(false)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  useEffect(() => {
    activeSessionIdRef.current = session.session_id
  }, [session.session_id])

  const isFocusedDirectSubmit = initialMode === 'direct_submit' && mode === 'direct_submit'
  const isBusy = loading || submitting || retrying

  useEffect(() => {
    if (!open) {
      setModeOverride(null)
      setResponse(null)
      setError(null)
      setErrorValidationItems([])
      setRefreshNonce(0)
      setSubmitting(false)
      setRetrying(false)
      setSubmissionResult(null)
      setShowRawPayload(false)
      return
    }

    setModeOverride(null)
    setResponse(null)
    setError(null)
    setErrorValidationItems([])
    setRefreshNonce(0)
    setSubmitting(false)
    setRetrying(false)
    setSubmissionResult(null)
    setShowRawPayload(false)
  }, [initialMode, open, session.session_id])

  useEffect(() => {
    if (!open) {
      return
    }

    let cancelled = false

    setLoading(true)
    setResponse(null)
    setError(null)
    setErrorValidationItems([])

    const previewRequest = {
      session_id: session.session_id,
      mode,
      include_payload: true,
      ...(hasExpectedEnvelopeRevisions(expectedEnvelopeRevisions)
        ? { expected_envelope_revisions: expectedEnvelopeRevisions }
        : {}),
    }

    void fetchSubmissionPreview(previewRequest)
      .then((nextResponse) => {
        if (cancelled) {
          return
        }

        setResponse(nextResponse)
      })
      .catch((fetchError) => {
        if (cancelled) {
          return
        }

        const parsed = parseSubmitError(fetchError)
        setResponse(null)
        setError(parsed.message || 'Unable to load submission preview.')
        setErrorValidationItems(parsed.validationErrors)
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false)
        }
      })

    return () => {
      cancelled = true
    }
  }, [
    expectedEnvelopeRevisions,
    mode,
    open,
    refreshNonce,
    session.session_id,
  ])

  const candidateLabels = useMemo(
    () => new Map(candidates.map((candidate) => [candidate.candidate_id, candidate.display_label])),
    [candidates],
  )
  const readiness = response?.submission.readiness ?? []
  const readyCount = readiness.filter((item) => item.ready).length
  const blockedCount = readiness.filter(readinessItemBlocksAction).length
  const hasReadinessData = readiness.length > 0
  const readinessBlocksAction = !hasReadinessData || blockedCount > 0
  const blockingValidationIssues = countBlockingValidationIssues(response)
  const validationSummary = formatValidationSummary(response)
  const exportPayload = response?.submission.payload
  const hasExportBundle = Boolean(
    exportPayload
      && (exportPayload.payload_text || exportPayload.filename || exportPayload.content_type),
  )
  const previewResolvedSubmitTarget = response?.submission.target_key ?? null
  const hasPreviewResolvedSubmitTarget = Boolean(previewResolvedSubmitTarget)

  const previewValidationErrors = useMemo(() => {
    const raw = response?.submission.validation_errors ?? []
    const cleaned = raw.map((item) => item.trim()).filter(Boolean)
    if (cleaned.length > 0) {
      return Array.from(new Set(cleaned))
    }
    const fallback = response?.submission.response_message?.trim()
    if (
      fallback
      && (
        response?.submission.status === 'validation_errors'
        || response?.submission.submission_state?.preflight_ready === false
      )
    ) {
      return [fallback]
    }
    return []
  }, [response])

  const preflightBlocked = Boolean(
    mode === 'direct_submit'
      && response
      && (
        response.submission.status === 'validation_errors'
        || previewValidationErrors.length > 0
        || response.submission.submission_state?.preflight_ready === false
      ),
  )

  const topicTagSummary = useMemo(
    () => (mode === 'direct_submit' ? extractDirectSubmitTopicTagSummary(response, session) : null),
    [mode, response, session],
  )

  const canDownload = Boolean(
    mode === 'export'
      && !loading
      && readyCount > 0
      && hasExportBundle
      && !readinessBlocksAction,
  )
  const canSubmit = Boolean(
    mode === 'direct_submit'
      && !loading
      && !submitting
      && !retrying
      && !submissionResult
      && hasPreviewResolvedSubmitTarget
      && onSubmit
      && response
      && readyCount > 0
      && !readinessBlocksAction
      && !preflightBlocked,
  )

  const resultIsAccepted = Boolean(
    submissionResult
      && (submissionResult.status === 'accepted' || submissionResult.status === 'queued'),
  )
  const resultCanRetry = Boolean(
    submissionResult
      && onRetry
      && (submissionResult.status === 'pending' || submissionResult.status === 'failed'),
  )

  function handleSelectMode(nextMode: SubmissionMode) {
    setSubmissionResult(null)
    setResponse(null)
    setError(null)
    setErrorValidationItems([])
    setModeOverride({ key: dialogContextKey, mode: nextMode })
  }

  async function handlePrimaryAction() {
    if (mode === 'preview') {
      setResponse(null)
      setRefreshNonce((current) => current + 1)
      return
    }

    if (mode === 'export') {
      if (response && exportPayload && canDownload) {
        downloadFile(
          exportPayload.payload_text ?? JSON.stringify(exportPayload.payload_json ?? {}, null, 2),
          exportPayload.content_type ?? 'application/json',
          exportPayload.filename ?? `curation-${response.submission.session_id}.json`,
        )
      }
      return
    }

    if (!response || !onSubmit || !canSubmit || submitInFlightRef.current) {
      return
    }

    const requestSessionId = session.session_id
    submitInFlightRef.current = true
    setSubmitting(true)
    setError(null)
    setErrorValidationItems([])
    try {
      const nextSubmission = await onSubmit(response)
      if (!mountedRef.current || activeSessionIdRef.current !== requestSessionId) {
        return
      }
      if (nextSubmission) {
        setSubmissionResult(nextSubmission)
      }
    } catch (submitError) {
      if (!mountedRef.current || activeSessionIdRef.current !== requestSessionId) {
        return
      }
      const parsed = parseSubmitError(submitError)
      setError(parsed.message)
      setErrorValidationItems(parsed.validationErrors)
    } finally {
      submitInFlightRef.current = false
      if (mountedRef.current && activeSessionIdRef.current === requestSessionId) {
        setSubmitting(false)
      }
    }
  }

  async function handleRetryAction() {
    if (!submissionResult || !onRetry || retrying || retryInFlightRef.current) {
      return
    }

    const requestSessionId = session.session_id
    retryInFlightRef.current = true
    setRetrying(true)
    setError(null)
    setErrorValidationItems([])
    try {
      const nextSubmission = await onRetry(submissionResult)
      if (!mountedRef.current || activeSessionIdRef.current !== requestSessionId) {
        return
      }
      if (nextSubmission) {
        setSubmissionResult(nextSubmission)
      }
    } catch (retryError) {
      if (!mountedRef.current || activeSessionIdRef.current !== requestSessionId) {
        return
      }
      const parsed = parseSubmitError(retryError)
      setError(parsed.message)
      setErrorValidationItems(parsed.validationErrors)
    } finally {
      retryInFlightRef.current = false
      if (mountedRef.current && activeSessionIdRef.current === requestSessionId) {
        setRetrying(false)
      }
    }
  }

  function handleRecheck() {
    setSubmissionResult(null)
    setResponse(null)
    setError(null)
    setErrorValidationItems([])
    setRefreshNonce((current) => current + 1)
  }

  const dialogTitle = isFocusedDirectSubmit
    ? (resultIsAccepted ? 'Submission recorded' : 'Confirm submission')
    : 'Submission preview'

  const showObjectReadinessCard =
    mode !== 'direct_submit'
    || !topicTagSummary
    || blockedCount > 0
    || !hasReadinessData
    || (loading && !response)

  const showSessionValidationBanner = Boolean(
    validationSummary
      && (mode !== 'direct_submit' || !topicTagSummary || blockingValidationIssues > 0),
  )

  return (
    <Dialog
      open={open}
      onClose={isBusy ? undefined : onClose}
      fullWidth
      maxWidth={isFocusedDirectSubmit ? 'md' : 'lg'}
    >
      <DialogTitle>{dialogTitle}</DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2.5}>
          <Stack
            direction={{ xs: 'column', md: 'row' }}
            spacing={1.5}
            sx={{ justifyContent: 'space-between' }}
          >
            <Box>
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                {session.document.title}
              </Typography>
              {!isFocusedDirectSubmit ? (
                <>
                  <Typography variant="h6">
                    {MODE_COPY[mode].title}
                  </Typography>
                  <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                    {MODE_COPY[mode].description}
                  </Typography>
                </>
              ) : (
                <Typography variant="body2" sx={{ color: 'text.secondary', mt: 0.25 }}>
                  {resultIsAccepted
                    ? 'This direct submission has been recorded for this session.'
                    : MODE_COPY.direct_submit.description}
                </Typography>
              )}
            </Box>

            {!isFocusedDirectSubmit ? (
              <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
                <Button
                  onClick={() => handleSelectMode('preview')}
                  startIcon={<PreviewRoundedIcon />}
                  variant={mode === 'preview' ? 'contained' : 'outlined'}
                >
                  Preview mode
                </Button>
                <Button
                  onClick={() => handleSelectMode('export')}
                  startIcon={<DownloadRoundedIcon />}
                  variant={mode === 'export' ? 'contained' : 'outlined'}
                >
                  Export mode
                </Button>
                <Button
                  onClick={() => handleSelectMode('direct_submit')}
                  startIcon={<SendRoundedIcon />}
                  variant={mode === 'direct_submit' ? 'contained' : 'outlined'}
                >
                  Submit mode
                </Button>
              </Stack>
            ) : null}
          </Stack>

          {error ? (
            <Alert data-testid="submission-dialog-error-alert" severity="error">
              <ErrorMessageList items={errorValidationItems} message={error} />
            </Alert>
          ) : null}

          {submissionResult ? (
            <SubmissionResultPanel submission={submissionResult} />
          ) : null}

          {showSessionValidationBanner ? (
            <Alert severity={blockingValidationIssues > 0 ? 'warning' : 'info'}>
              Session validation summary: {validationSummary}
            </Alert>
          ) : null}

          {mode === 'export' && !loading && response && !hasExportBundle ? (
            <Alert severity="info">
              No exporter is configured for this adapter yet. You can still inspect the assembled
              payload below.
            </Alert>
          ) : null}

          {mode === 'export' && !loading && response && hasExportBundle && !canDownload ? (
            <Alert severity="warning">
              Resolve export blockers before downloading a bundle.
            </Alert>
          ) : null}

          {mode === 'direct_submit' && !loading && response && !hasPreviewResolvedSubmitTarget ? (
            <Alert severity="warning">
              Submission target readiness is unavailable for this preview.
            </Alert>
          ) : null}

          {!loading && response && !hasReadinessData ? (
            <Alert severity="warning">
              Readiness data is unavailable. Export and submission actions are disabled.
            </Alert>
          ) : null}

          {!loading && response && !submissionResult && mode === 'direct_submit' && preflightBlocked ? (
            <Alert data-testid="direct-submit-preflight-alert" severity="warning">
              <AlertTitle>Cannot submit yet</AlertTitle>
              <ErrorMessageList
                items={previewValidationErrors}
                message={response.submission.response_message ?? 'Resolve pre-flight blockers before submitting.'}
              />
            </Alert>
          ) : null}

          {!loading && response && !submissionResult && mode === 'direct_submit' && blockedCount > 0 ? (
            <Alert severity="warning">
              Resolve readiness blockers before submission. Finding waivers only unblock when
              validator binding policy allows them.
            </Alert>
          ) : null}

          {loading ? (
            <Paper data-testid="submission-preview-loading" variant="outlined" sx={{ p: 2 }}>
              <Stack direction="row" spacing={1.25} sx={{ alignItems: 'center' }}>
                <CircularProgress size={18} />
                <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                  {mode === 'direct_submit'
                    ? 'Running pre-flight checks and building submission summary...'
                    : 'Building submission preview...'}
                </Typography>
              </Stack>
            </Paper>
          ) : null}

          {topicTagSummary && !loading ? (
            <DirectSubmitSummaryCard
              destinationLabel={destinationLabel}
              preflightBlocked={preflightBlocked}
              readinessBlocked={readinessBlocksAction}
              summary={topicTagSummary}
            />
          ) : null}

          {(!isFocusedDirectSubmit || (!topicTagSummary && !loading)) ? (
            <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
              <Chip
                color="success"
                label={`${readyCount} ready`}
                size="small"
                variant="outlined"
              />
              <Chip
                color={blockedCount === 0 ? 'default' : 'warning'}
                label={`${blockedCount} blocked`}
                size="small"
                variant="outlined"
              />
              {response?.submission.payload?.filename ? (
                <Chip
                  label={response.submission.payload.filename}
                  size="small"
                  variant="outlined"
                />
              ) : null}
            </Stack>
          ) : null}

          {showObjectReadinessCard && !loading ? (
            <Paper variant="outlined" sx={{ p: 2 }}>
              <Stack spacing={1.5}>
                <Typography variant="subtitle1">Object readiness</Typography>
                {readiness.length === 0 ? (
                  <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                    No object readiness data is available yet.
                  </Typography>
                ) : (
                  readiness.map((item) => (
                    <Box key={item.candidate_id}>
                      <Stack
                        direction={{ xs: 'column', sm: 'row' }}
                        spacing={1}
                        sx={{ justifyContent: 'space-between' }}
                      >
                        <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
                          {item.ready ? (
                            <CheckCircleOutlineRoundedIcon color="success" fontSize="small" />
                          ) : (
                            <ErrorOutlineRoundedIcon color="warning" fontSize="small" />
                          )}
                          <Typography variant="subtitle2">
                            {candidateLabels.get(item.candidate_id) ?? item.candidate_id}
                          </Typography>
                        </Stack>
                        <Chip
                          color={item.ready ? 'success' : 'warning'}
                          label={item.ready ? 'Ready' : 'Blocked'}
                          size="small"
                          variant={item.ready ? 'outlined' : 'filled'}
                        />
                      </Stack>

                      {item.blocking_reasons.length > 0 ? (
                        <Typography variant="body2" sx={{ color: 'text.secondary', mt: 0.75 }}>
                          {item.blocking_reasons.join(' ')}
                        </Typography>
                      ) : null}
                      <BlockerList blockers={item.blockers} />
                      {item.warnings.length > 0 ? (
                        <Typography variant="body2" sx={{ color: 'text.secondary', mt: 0.75 }}>
                          {item.warnings.join(' ')}
                        </Typography>
                      ) : null}
                      <Divider sx={{ mt: 1.5 }} />
                    </Box>
                  ))
                )}
              </Stack>
            </Paper>
          ) : null}

          {topicTagSummary && mode === 'direct_submit' ? (
            <Paper variant="outlined" sx={{ p: 1.5 }}>
              <ButtonBase
                aria-expanded={showRawPayload}
                data-testid="toggle-raw-payload-button"
                onClick={() => setShowRawPayload((current) => !current)}
                sx={{
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  textAlign: 'left',
                  px: 0.5,
                  py: 0.25,
                  borderRadius: 1,
                }}
              >
                <Typography variant="body2" sx={{ fontWeight: 500, color: 'text.secondary' }}>
                  {showRawPayload ? 'Hide raw JSON payload' : 'Show raw JSON payload'}
                </Typography>
                {showRawPayload ? (
                  <ExpandLessRoundedIcon fontSize="small" sx={{ color: 'text.secondary' }} />
                ) : (
                  <ExpandMoreRoundedIcon fontSize="small" sx={{ color: 'text.secondary' }} />
                )}
              </ButtonBase>
              <Collapse in={showRawPayload} unmountOnExit>
                <Box
                  component="pre"
                  data-testid="direct-submit-raw-payload"
                  sx={{
                    mt: 1.25,
                    mb: 0,
                    p: 1.75,
                    borderRadius: 1.5,
                    bgcolor: 'background.default',
                    overflowX: 'auto',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    fontSize: '0.8125rem',
                  }}
                >
                  {payloadPreview(response)}
                </Box>
              </Collapse>
            </Paper>
          ) : !(isFocusedDirectSubmit && loading) ? (
            <Paper variant="outlined" sx={{ p: 2 }}>
              <Stack spacing={1}>
                <Typography variant="subtitle1">Assembled payload</Typography>
                <Box
                  component="pre"
                  sx={{
                    m: 0,
                    p: 2,
                    borderRadius: 1.5,
                    bgcolor: 'background.default',
                    overflowX: 'auto',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    fontSize: '0.85rem',
                  }}
                >
                  {loading && !response ? 'Loading payload...' : payloadPreview(response)}
                </Box>
              </Stack>
            </Paper>
          ) : null}
        </Stack>
      </DialogContent>
      <DialogActions>
        {mode === 'direct_submit' && !resultIsAccepted && (preflightBlocked || Boolean(error) || Boolean(submissionResult && !resultCanRetry)) ? (
          <Button
            disabled={isBusy}
            onClick={handleRecheck}
            startIcon={<RefreshRoundedIcon fontSize="small" />}
            sx={{ mr: 'auto' }}
          >
            Re-check
          </Button>
        ) : null}

        <Button onClick={onClose} disabled={isBusy} variant={resultIsAccepted ? 'contained' : 'text'}>
          Close
        </Button>

        {resultCanRetry ? (
          <Button
            color={submissionResult?.status === 'pending' ? 'warning' : 'primary'}
            disabled={isBusy}
            onClick={() => void handleRetryAction()}
            startIcon={retrying ? <CircularProgress color="inherit" size={14} /> : <ReplayRoundedIcon fontSize="small" />}
            variant="contained"
          >
            {retrying ? 'Retrying...' : 'Retry submission'}
          </Button>
        ) : !resultIsAccepted ? (
          <Button
            onClick={() => void handlePrimaryAction()}
            disabled={
              isBusy
              || (mode === 'export' && !canDownload)
              || (mode === 'direct_submit' && !canSubmit)
            }
            variant="contained"
          >
            {submitting ? 'Submitting...' : MODE_COPY[mode].footerLabel}
          </Button>
        ) : null}
      </DialogActions>
    </Dialog>
  )
}
