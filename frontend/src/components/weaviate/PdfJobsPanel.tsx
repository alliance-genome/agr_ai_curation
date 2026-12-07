import React from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  CircularProgress,
  FormControl,
  InputLabel,
  LinearProgress,
  MenuItem,
  Pagination,
  Paper,
  Select,
  SelectChangeEvent,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material';
import { ExpandLess, ExpandMore, FileOpen } from '@mui/icons-material';
import PreparedReviewAndCurateButton from '@/features/curation/components/PreparedReviewAndCurateButton';
import { PDF_JOB_WINDOW_DAYS } from '@/features/documents/documentIntakeConfig';
import { getPausedSupplementResumeConflictMessage } from '@/features/documents/pausedSupplementAutoResume';
import { isSupplementAddJob } from '@/features/documents/pdfTerminalNotifications';
import {
  getJobSupplementProgress,
  hasLeftOutSupplements,
  isActivelyWaitingForSupplementsJob,
  isSupplementFileJob,
} from '@/features/documents/supplementProgress';
import { useLoadDocumentForChat } from '@/features/documents/useLoadDocumentForChat';
import { isActivePdfJobStatus, type PdfProcessingJob } from '../../services/weaviate';
import {
  LIBRARY_ADD_TEXT,
  PAUSED_SUPPLEMENT_WAIT_CHIP_LABEL,
  PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT,
  RETRY_OR_ADD_IN_LIBRARY_BUTTON_TEXT,
} from './paperFileReasonText';
import SupplementFilesList from './SupplementFilesList';

export interface PdfJobsPanelProps {
  jobs: PdfProcessingJob[];
  loading?: boolean;
  onCancelJob?: (jobId: string) => Promise<void>;
  onOpenPaperFiles?: (documentId: string) => void;
  /** Optional per-job recovery instruction surfaced after a permanent 409 on a still-paused wait. */
  resumeConflictMessages?: Record<string, string>;
  /** Configured provider short label for job/supplement copy (e.g. from `providerMetadata.shortLabel`). */
  providerShortLabel?: string | null;
  /** Configured provider display label fallback (e.g. from `providerMetadata.displayLabel`). */
  providerLabel?: string | null;
}

const statusColor = (status: PdfProcessingJob['status']): 'default' | 'primary' | 'success' | 'warning' | 'error' => {
  switch (status) {
    case 'running':
      return 'primary';
    case 'paused':
    case 'cancel_requested':
      return 'warning';
    case 'completed':
      return 'success';
    case 'failed':
      return 'error';
    case 'cancelled':
      return 'default';
    default:
      return 'default';
  }
};

const labelForStatus = (status: PdfProcessingJob['status']): string => {
  switch (status) {
    case 'paused':
      return PAUSED_SUPPLEMENT_WAIT_CHIP_LABEL;
    case 'cancel_requested':
      return 'Cancel Requested';
    case 'cancelled':
      return 'Cancelled';
    case 'running':
      return 'Running';
    case 'completed':
      return 'Completed';
    case 'failed':
      return 'Failed';
    default:
      return 'Pending';
  }
};

const isActiveJob = (job: PdfProcessingJob): boolean => {
  return isActivePdfJobStatus(job.status);
};

const canCancel = (job: PdfProcessingJob): boolean => {
  return job.status === 'pending' || job.status === 'running' || job.status === 'paused';
};

const canDismiss = (job: PdfProcessingJob): boolean => {
  return job.status === 'completed' || job.status === 'failed' || job.status === 'cancelled';
};

// A job only completes after its document is fully processed and embedded,
// which is the same readiness the document list requires before it enables
// Load for chat and Review & Curate.
const canOpenDocument = (job: PdfProcessingJob): boolean => {
  return job.status === 'completed' && Boolean(job.document_id);
};

const canRetryOrAddSupplementsInLibrary = (
  job: PdfProcessingJob,
  hasLeftOut: boolean,
): boolean => {
  if (!job.document_id || !hasLeftOut) {
    return false;
  }
  if (job.status === 'completed') {
    return true;
  }
  return isSupplementFileJob(job) && (job.status === 'failed' || job.status === 'cancelled');
};

const conversionSummary = (
  job: PdfProcessingJob,
  configuredProviderName?: string | null,
): string | null => {
  const documentSource = job.metadata?.document_source;
  if (!documentSource || typeof documentSource !== 'object') {
    return null;
  }
  // Provider conversion is reference-wide; render only aggregate status and
  // optional job ID here, never per-file progress, classes, or error details (ALL-1343).
  const payload = documentSource as Record<string, unknown>;
  const conversionStatus =
    typeof payload.conversion_status === 'string' && payload.conversion_status.trim()
      ? payload.conversion_status.trim()
      : null;
  if (!conversionStatus) {
    return null;
  }
  const conversionJobId =
    typeof payload.conversion_job_id === 'string' && payload.conversion_job_id.trim()
      ? payload.conversion_job_id.trim()
      : null;
  const statusLine = configuredProviderName
    ? `${configuredProviderName} conversion status: ${conversionStatus}`
    : `Conversion status: ${conversionStatus}`;
  return conversionJobId ? `${statusLine} (job ${conversionJobId})` : statusLine;
};

const PdfJobsPanel: React.FC<PdfJobsPanelProps> = ({
  jobs,
  loading = false,
  onCancelJob,
  onOpenPaperFiles,
  resumeConflictMessages,
  providerShortLabel,
  providerLabel,
}) => {
  const loadDocumentForChat = useLoadDocumentForChat();
  const [dismissedJobIds, setDismissedJobIds] = React.useState<Set<string>>(new Set());
  const [page, setPage] = React.useState(1);
  const [rowsPerPage, setRowsPerPage] = React.useState(5);
  const configuredProviderName = providerShortLabel?.trim() || providerLabel?.trim() || null;
  const visibleJobs = React.useMemo(
    () => jobs.filter((job) => !dismissedJobIds.has(job.job_id)),
    [dismissedJobIds, jobs]
  );
  const hasJobs = visibleJobs.length > 0;
  const activeCount = visibleJobs.filter(isActiveJob).length;
  const hiddenCount = jobs.length - visibleJobs.length;
  const [expanded, setExpanded] = React.useState(() => loading || activeCount > 0);
  const totalPages = Math.max(1, Math.ceil(visibleJobs.length / rowsPerPage));

  React.useEffect(() => {
    setDismissedJobIds((previous) => {
      if (previous.size === 0) {
        return previous;
      }

      const validJobIds = new Set(jobs.map((job) => job.job_id));
      const next = new Set(Array.from(previous).filter((jobId) => validJobIds.has(jobId)));
      return next.size === previous.size ? previous : next;
    });
  }, [jobs]);

  React.useEffect(() => {
    setPage((previousPage) => Math.min(previousPage, totalPages));
  }, [totalPages]);

  React.useEffect(() => {
    if (loading || activeCount > 0) {
      setExpanded(true);
    }
  }, [activeCount, loading]);

  const pageStart = (page - 1) * rowsPerPage;
  const pageEnd = pageStart + rowsPerPage;
  const pagedJobs = visibleJobs.slice(pageStart, pageEnd);

  const handleRowsPerPageChange = (event: SelectChangeEvent<number>) => {
    const nextRows = Number(event.target.value) || 5;
    setRowsPerPage(nextRows);
    setPage(1);
  };

  return (
    <Paper
      variant="outlined"
      sx={{
        p: 2,
        mb: 2,
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      <Stack
        direction="row"
        sx={{
          alignItems: "center",
          justifyContent: "space-between",
          mb: 1
        }}>
        <Typography variant="h6">PDF Jobs</Typography>
        <Stack direction="row" spacing={1} sx={{
          alignItems: "center"
        }}>
          <Chip size="small" color={activeCount > 0 ? 'primary' : 'default'} label={`${activeCount} active`} />
          {hiddenCount > 0 && (
            <Button
              size="small"
              onClick={() => setDismissedJobIds(new Set())}
              aria-label={`Show ${hiddenCount} hidden PDF jobs`}
            >
              Show Hidden ({hiddenCount})
            </Button>
          )}
          <Button
            size="small"
            onClick={() => setExpanded((previousExpanded) => !previousExpanded)}
            aria-label={expanded ? 'Collapse PDF jobs' : 'Expand PDF jobs'}
            endIcon={expanded ? <ExpandLess fontSize="small" /> : <ExpandMore fontSize="small" />}
          >
            {expanded ? 'Hide' : 'Show'}
          </Button>
        </Stack>
      </Stack>

      {!expanded && (
        <Typography variant="caption" sx={{
          color: "text.secondary"
        }}>
          Panel collapsed
        </Typography>
      )}

      <Collapse in={expanded} timeout="auto" unmountOnExit>
        {loading && (
          <Stack
            direction="row"
            spacing={1}
            sx={{
              alignItems: "center",
              py: 1,
              minHeight: 24
            }}>
            <CircularProgress size={16} />
            <Typography variant="body2" sx={{
              color: "text.secondary"
            }}>
              Loading jobs...
            </Typography>
          </Stack>
        )}

        {!loading && !hasJobs && (
          <Alert severity="info" sx={{ mt: 1 }}>
            No PDF jobs in the last {PDF_JOB_WINDOW_DAYS}{' '}
            {PDF_JOB_WINDOW_DAYS === 1 ? 'day' : 'days'}.
          </Alert>
        )}

        <Stack
          spacing={1.5}
          sx={{
            mt: hasJobs ? 1 : 0,
            minHeight: hasJobs ? 120 : 0,
            maxHeight: 340,
            overflowY: 'auto',
            pr: 0.5,
          }}
        >
          {pagedJobs.map((job) => {
            const progress = Math.max(0, Math.min(100, job.progress_percentage ?? 0));
            const isPaused = job.status === 'paused';
            const conflictInstruction = isPaused
              ? (resumeConflictMessages?.[job.job_id]?.trim() || getPausedSupplementResumeConflictMessage(job) || undefined)
              : undefined;
            const message = isPaused
              ? (conflictInstruction || PAUSED_SUPPLEMENT_WAIT_STATUS_TEXT)
              : (job.error_message || job.message || 'Processing...');
            const updatedLabel = job.updated_at ? new Date(job.updated_at).toLocaleString() : 'unknown';
            const providerConversionSummary = conversionSummary(job, configuredProviderName);
            const rawSupplementProgress = getJobSupplementProgress(job);
            const isSupplementAdd = isSupplementAddJob(job);
            const isActivelyWaitingForSupplements = isActivelyWaitingForSupplementsJob(job);
            const supplementProgress = rawSupplementProgress
              ? (isActivelyWaitingForSupplements
                ? rawSupplementProgress
                : { ...rawSupplementProgress, supplement_wait_ends_at: null })
              : null;
            const showOpenDocumentActions = canOpenDocument(job);
            const showRetryOrAddInLibrary = Boolean(
              onOpenPaperFiles && canRetryOrAddSupplementsInLibrary(job, hasLeftOutSupplements(supplementProgress)),
            );

            return (
              <Box key={job.job_id} sx={{ border: '1px solid', borderColor: 'divider', borderRadius: 1, p: 1.5 }}>
                <Stack
                  direction="row"
                  spacing={1}
                  sx={{
                    alignItems: "center",
                    justifyContent: "space-between"
                  }}>
                  <Box sx={{ minWidth: 0 }}>
                    <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minWidth: 0 }}>
                      <Typography variant="body2" noWrap sx={{
                        fontWeight: 600
                      }}>
                        {job.filename || job.document_id}
                      </Typography>
                      {isSupplementAdd && (
                        <Chip
                          label={LIBRARY_ADD_TEXT.addingFilesHeading}
                          size="small"
                          variant="outlined"
                        />
                      )}
                    </Stack>
                    <Typography variant="caption" noWrap sx={{
                      color: "text.secondary"
                    }}>
                      Job {job.job_id}
                    </Typography>
                  </Box>
                  <Stack direction="row" spacing={1} sx={{
                    alignItems: "center"
                  }}>
                    <Chip label={labelForStatus(job.status)} size="small" color={statusColor(job.status)} />
                    {onCancelJob && (
                      <Tooltip title={canCancel(job) ? 'Cancel job' : 'Cancellation unavailable'}>
                        <span>
                          <Button
                            size="small"
                            variant={canCancel(job) ? 'contained' : 'outlined'}
                            color={canCancel(job) ? 'error' : 'inherit'}
                            disabled={!canCancel(job)}
                            onClick={() => {
                              void onCancelJob(job.job_id);
                            }}
                            sx={{ minWidth: 86 }}
                          >
                            Cancel
                          </Button>
                        </span>
                      </Tooltip>
                    )}
                    {canDismiss(job) && (
                      <Tooltip title="Hide from this list">
                        <Button
                          size="small"
                          variant="outlined"
                          color="inherit"
                          onClick={() => {
                            setDismissedJobIds((previous) => {
                              const next = new Set(previous);
                              next.add(job.job_id);
                              return next;
                            });
                          }}
                          sx={{ minWidth: 86 }}
                        >
                          Hide
                        </Button>
                      </Tooltip>
                    )}
                  </Stack>
                </Stack>

                <LinearProgress
                  variant="determinate"
                  value={progress}
                  color={isPaused ? 'warning' : 'primary'}
                  sx={{ mt: 1, height: 6, borderRadius: 3 }}
                />
                <Typography
                  variant="caption"
                  sx={{
                    color: "text.secondary",
                    display: 'block',
                    mt: 0.5
                  }}>
                  {progress}% • {message}
                </Typography>
                {providerConversionSummary && (
                  <Typography
                    variant="caption"
                    sx={{
                      color: "text.secondary",
                      display: 'block',
                      mt: 0.25
                    }}>
                    {providerConversionSummary}
                  </Typography>
                )}
                {supplementProgress && (
                  <SupplementFilesList
                    progress={supplementProgress}
                    currentStage={job.current_stage}
                    providerShortLabel={providerShortLabel}
                    providerLabel={providerLabel}
                    compact
                  />
                )}
                <Typography variant="caption" noWrap sx={{
                  color: "text.secondary",
                  display: 'block',
                  mt: supplementProgress ? 0.5 : 0
                }}>
                  Updated: {updatedLabel}
                </Typography>
                {(showOpenDocumentActions || showRetryOrAddInLibrary) && (
                  <Stack direction="row" spacing={1} sx={{ mt: 1, flexWrap: 'wrap', rowGap: 1 }}>
                    {showOpenDocumentActions && (
                      <>
                        <Button
                          size="small"
                          variant="outlined"
                          color="success"
                          startIcon={<FileOpen fontSize="small" />}
                          onClick={() => loadDocumentForChat({ id: job.document_id, filename: job.filename })}
                        >
                          Load for chat
                        </Button>
                        <PreparedReviewAndCurateButton
                          documentId={job.document_id}
                          label="Load for curation"
                          variant="outlined"
                          size="small"
                        />
                      </>
                    )}
                    {showRetryOrAddInLibrary && onOpenPaperFiles && (
                      <Button
                        size="small"
                        variant="outlined"
                        color="primary"
                        onClick={() => onOpenPaperFiles(job.document_id)}
                      >
                        {RETRY_OR_ADD_IN_LIBRARY_BUTTON_TEXT}
                      </Button>
                    )}
                  </Stack>
                )}
              </Box>
            );
          })}
        </Stack>

        <Stack
          direction={{ xs: 'column', sm: 'row' }}
          spacing={1.5}
          sx={{
            alignItems: { xs: 'stretch', sm: 'center' },
            justifyContent: "space-between",
            mt: 2,
            minHeight: 44
          }}>
          <Typography variant="caption" sx={{
            color: "text.secondary"
          }}>
            {hasJobs
              ? `Showing ${pageStart + 1}-${Math.min(pageEnd, visibleJobs.length)} of ${visibleJobs.length}`
              : 'No jobs to display'}
          </Typography>
          <Stack direction="row" spacing={1.5} sx={{
            alignItems: "center"
          }}>
            <FormControl size="small" sx={{ minWidth: 110 }} disabled={!hasJobs}>
              <InputLabel id="pdf-jobs-rows-per-page-label">Rows</InputLabel>
              <Select<number>
                labelId="pdf-jobs-rows-per-page-label"
                label="Rows"
                value={rowsPerPage}
                onChange={handleRowsPerPageChange}
              >
                <MenuItem value={5}>5 / page</MenuItem>
                <MenuItem value={10}>10 / page</MenuItem>
                <MenuItem value={20}>20 / page</MenuItem>
              </Select>
            </FormControl>
            <Pagination
              count={totalPages}
              page={page}
              onChange={(_event, nextPage) => setPage(nextPage)}
              size="small"
              color="primary"
              disabled={!hasJobs}
            />
          </Stack>
        </Stack>
      </Collapse>
    </Paper>
  );
};

export default PdfJobsPanel;
