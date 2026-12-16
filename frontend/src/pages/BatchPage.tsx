import type {
  BatchCurationSessionsResponse,
  BatchDocumentProvenance,
  BatchDocumentResponse,
  BatchDocumentStatus,
  BatchFileRead,
  BatchListResponse,
  BatchOutputBranch,
  BatchResponse,
  BatchResultFile,
  BatchSummary,
  BatchValidationResponse,
} from '../types/batch';
import { subscribeToBatchProgress } from './batchProgressStream';
import {
  canShowFilesReadProvenance,
  DEFAULT_BATCH_SKIP_REASON,
  formatFileReadItemLabel,
  formatFilesReadSummary,
  formatRunCountSummary,
  getSetupSkipWarning,
  parseDocumentProvenanceMap,
  parseOptionalFilesRead,
  parseOptionalSelectedFileIds,
  parseOptionalSkipReason,
  reconcileSelectedFileIds,
  selectFileIdsForShortcut,
  type BatchReadingShortcut,
} from './batchReadingHelpers';
import React, { useCallback, useContext, useRef, useState, useEffect } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import {
  Box,
  Paper,
  Typography,
  Button,
  ButtonBase,
  Divider,
  FormControl,
  FormControlLabel,
  Select,
  MenuItem,
  Alert,
  LinearProgress,
  IconButton,
  Switch,
  Tooltip,
  Snackbar,
  Menu,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  CircularProgress,
} from '@mui/material';
import { alpha, useTheme, type Theme } from '@mui/material/styles';
import {
  Description as DocumentIcon,
  PlayArrow as StartIcon,
  Stop as CancelIcon,
  Download as DownloadIcon,
  Add as AddIcon,
  MoreVert as MoreVertIcon,
  ContentCopy as ContentCopyIcon,
  RateReview as RateReviewIcon,
  InfoOutlined as InfoOutlinedIcon,
  ExpandMore as ExpandMoreIcon,
  ExpandLess as ExpandLessIcon,
  Close as CloseIcon,
  ReceiptLong as AuditLogIcon,
  CheckCircleOutlined as ValidFlowIcon,
  ErrorOutlined as InvalidFlowIcon,
  SwapHoriz as ChangePapersIcon,
} from '@mui/icons-material';
import { useLocation, useNavigate } from 'react-router-dom';
import AuditPanel from '../components/AuditPanel';
import { AuditEvent, AuditEventType } from '../types/AuditEvent';
import { generateAuditEventId } from '../utils/auditHelpers';
import FeedbackDialog from '../components/Chat/FeedbackDialog';
import { submitFeedback } from '../services/feedbackService';
import { useAuth } from '../contexts/AuthContext';
import AuthoritativeReviewAndCurateButton from '@/features/curation/components/AuthoritativeReviewAndCurateButton';
import {
  RESULT_QUOTES_REMOVED_FILE_ERROR_CODE,
  readCurationApiErrorWithCode,
} from '@/features/curation/services/api';
import { LIBRARY_REMOVE_TEXT } from '@/components/weaviate/paperFileReasonText';
import { listFlows, type FlowSummaryResponse } from '@/services/agentStudioService';
import { buildBatchAuditStorageKey } from '@/lib/aiCurationLocalCache';
import { safeGetJson, safeRemoveItem, safeSetJson } from '@/lib/browserStorage';
import FileReadingMenu, { getReadyViewerFiles } from '@/components/documents/FileReadingMenu';
import { onPaperFilesRefresh } from '@/components/pdfViewer/pdfEvents';
import {
  ViewerFilesContractError,
  fetchViewerFiles,
  parsePendingSupplements,
  type PendingSupplement,
  type ViewerFile,
} from '@/components/pdfViewer/viewerFiles';
import { PAPER_FILES_PENDING_POLL_INTERVAL_MS } from '@/features/documents/documentIntakeConfig';
import {
  formatBatchRunCombinedPendingSupplementsNote,
  formatBatchSetupPendingSupplementsWarning,
} from '@/features/documents/pendingSupplements';
import SetAsideRecordsDialog, { type SetAsidePaper } from '@/features/curation/setAside/SetAsideRecordsDialog';
import {
  type FlowSetAsideSummary,
  isFlowSetAsideSummary,
  isLeftOutSomewhere,
  recordCountText,
  setAsideAuditMessage,
  setAsideFinishedLabel,
  setAsidePlacement,
  setAsideViewButtonLabel,
} from '@/features/curation/setAside/setAsideSummary';
import {
  getTactileButtonSx,
  getTactileIconButtonSx,
  tactileButtonSx,
  tactileIconButtonSx,
} from '../components/common/buttonStyles';
import { MONO_FONT_FAMILY } from '../theme';

// Valid audit event types that should be shown in the batch audit panel
// NOTE: Excludes AGENT_THINKING because it emits per-token events that
// flood the panel. AGENT_GENERATING is kept as it's emitted once per phase.
const VALID_AUDIT_EVENT_TYPES: Set<string> = new Set([
  'SUPERVISOR_START',
  'SUPERVISOR_DISPATCH',
  'CREW_START',
  'AGENT_COMPLETE',
  'AGENT_GENERATING',
  // 'AGENT_THINKING' - excluded: per-token events create noise in batch mode
  'TOOL_START',
  'TOOL_COMPLETE',
  'LLM_CALL',
  'SUPERVISOR_RESULT',
  'SUPERVISOR_COMPLETE',
  'SUPERVISOR_ERROR',
  'SPECIALIST_RETRY',
  'SPECIALIST_RETRY_SUCCESS',
  'SPECIALIST_ERROR',
  'FORMATTER_PROCESSING',
  'DOMAIN_PLAN_CREATED',
  'DOMAIN_PLANNING',
  'DOMAIN_EXECUTION_START',
  'DOMAIN_COMPLETED',
  'DOMAIN_CATEGORY_ERROR',
  'DOMAIN_SKIPPED',
  'FLOW_STEP_TIMING',
  'FLOW_VALIDATION_GROUP_TIMING',
  'FILE_READY',
]);

// Helper to check if an event type is a valid audit event
const isValidAuditEventType = (type: string): type is AuditEventType => {
  return VALID_AUDIT_EVENT_TYPES.has(type);
};

// Batch status types
type BatchStatus = 'setup' | 'running' | 'completed' | 'cancelled';
type DocumentStatus = BatchDocumentStatus;

interface BatchStatusStreamEvent {
  type: 'BATCH_STATUS';
  completed_documents: number;
  failed_documents: number;
  skipped_documents: number;
  review_pending_documents: number;
  review_exhausted_documents: number;
  interrupted_documents: number;
  document_provenance?: Record<string, BatchDocumentProvenance>;
}

interface DocumentStatusStreamEventBase {
  type: 'DOCUMENT_STATUS';
  batch_id: string;
  batch_document_id: string;
  document_id: string;
  position: number;
  selected_file_ids?: string[] | null;
  files_read?: BatchFileRead[] | null;
  extraction_pending_supplements?: PendingSupplement[];
  skip_reason?: string | null;
  result_files: BatchResultFile[];
  output_status?: BatchDocument['output_status'];
  output_branches?: BatchOutputBranch[];
  processing_time_ms?: number;
  trace_id?: string;
  adapter_keys?: string[];
  extraction_result_ids?: string[];
  extraction_result_refs?: Array<Record<string, unknown>>;
  flow_run_id?: string;
  origin_session_id?: string;
  review_session_ids?: string[] | null;
  review_details?: Record<string, unknown> | null;
}

type DocumentStatusStreamEvent = DocumentStatusStreamEventBase & (
  | { status: 'failed'; error_message: string }
  | { status: Exclude<DocumentStatus, 'failed'>; error_message?: string | null }
);

interface BatchCompleteStreamEvent {
  type: 'BATCH_COMPLETE';
  status: 'completed' | 'cancelled';
  completed_documents: number;
  failed_documents: number;
  skipped_documents: number;
  review_pending_documents: number;
  review_exhausted_documents: number;
  interrupted_documents: number;
  partial_documents: number;
  total_documents: number;
  document_provenance?: Record<string, BatchDocumentProvenance>;
}

interface BatchErrorStreamEvent {
  type: 'ERROR';
  message: string;
}

// These are the non-batch stream events this page actively consumes. Other
// broadcaster events fall through and are ignored unless they are audit events.
interface FlowBatchStreamEvent {
  type: AuditEventType | 'CURATION_HANDOFF_READY' | 'CURATION_HANDOFF_NOTICE' | 'RUN_STARTED' | 'BATCH_STREAM_COMPLETE';
  timestamp?: string;
  details?: Record<string, unknown>;
  document_id?: string;
  origin_session_id?: string;
  session_id?: string;
  trace_id?: string;
}

type BatchStreamEvent =
  | BatchStatusStreamEvent
  | DocumentStatusStreamEvent
  | BatchCompleteStreamEvent
  | BatchErrorStreamEvent
  | FlowBatchStreamEvent;

const DOCUMENT_STATUSES = [
  'pending',
  'processing',
  'completed',
  'failed',
  'skipped',
  'review_pending',
  'review_exhausted',
  'interrupted',
] as const;
const BATCH_COMPLETION_STATUSES = ['completed', 'cancelled'] as const;

function extractBatchApiErrorMessages(payload: unknown, fallback: string): string[] {
  if (!payload || typeof payload !== 'object') {
    return [fallback];
  }
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === 'string' && detail.trim()) {
    return [detail.trim()];
  }
  if (Array.isArray(detail)) {
    const messages = detail
      .map((entry) => {
        if (typeof entry === 'string' && entry.trim()) {
          return entry.trim();
        }
        if (!entry || typeof entry !== 'object') {
          return '';
        }
        const record = entry as Record<string, unknown>;
        const message =
          (typeof record.msg === 'string' && record.msg.trim()) ||
          (typeof record.message === 'string' && record.message.trim()) ||
          '';
        if (!message) {
          return '';
        }
        const loc = Array.isArray(record.loc)
          ? record.loc.filter((part) => typeof part === 'string' || typeof part === 'number').join('.')
          : '';
        return loc ? `${loc}: ${message}` : message;
      })
      .filter(Boolean);
    if (messages.length > 0) {
      return messages;
    }
  }
  if (detail && typeof detail === 'object') {
    const detailRecord = detail as Record<string, unknown>;
    if (Array.isArray(detailRecord.findings)) {
      const formatFinding = (finding: unknown): string => {
        if (!finding || typeof finding !== 'object') {
          return '';
        }
        const record = finding as Record<string, unknown>;
        return [record.message, record.fix_hint]
          .filter((value): value is string => typeof value === 'string' && value.trim().length > 0)
          .map((value) => value.trim())
          .join(' ');
      };
      const errorFindings = detailRecord.findings
        .filter((finding) => Boolean(finding && typeof finding === 'object' && (finding as Record<string, unknown>).severity === 'error'))
        .map(formatFinding)
        .filter(Boolean);
      if (errorFindings.length > 0) {
        return errorFindings;
      }
      const allFindings = detailRecord.findings.map(formatFinding).filter(Boolean);
      if (allFindings.length > 0) {
        return allFindings;
      }
    }
    if (typeof detailRecord.message === 'string' && detailRecord.message.trim()) {
      return [detailRecord.message.trim()];
    }
  }
  return [fallback];
}

export const requireBatchResultFiles = (value: unknown, documentId: unknown): BatchResultFile[] => {
  const isCanonicalResultFile = (item: unknown): item is BatchResultFile => {
    if (typeof item !== 'object' || item === null) return false;
    const candidate = item as Record<string, unknown>;
    return (
      typeof candidate.file_id === 'string' && candidate.file_id.trim().length > 0
      && typeof candidate.filename === 'string' && candidate.filename.trim().length > 0
      && typeof candidate.download_url === 'string' && candidate.download_url.trim().length > 0
    );
  };

  if (!Array.isArray(value) || !value.every(isCanonicalResultFile)) {
    throw new Error(
      `DOCUMENT_STATUS event for ${String(documentId)} omitted or corrupted the canonical result_files manifest`,
    );
  }
  return value;
};

const requireBatchEventNumber = (value: unknown, field: string, eventType: string): number => {
  if (typeof value !== 'number') {
    throw new Error(`${eventType} event omitted or corrupted the canonical ${field} field`);
  }
  return value;
};

const requireBatchEventString = (value: unknown, field: string, eventType: string): string => {
  if (typeof value !== 'string') {
    throw new Error(`${eventType} event omitted or corrupted the canonical ${field} field`);
  }
  return value;
};

const requireBatchEventEnum = <T extends string>(
  value: unknown,
  allowed: readonly T[],
  field: string,
  eventType: string,
): T => {
  if (typeof value !== 'string' || !allowed.includes(value as T)) {
    throw new Error(`${eventType} event omitted or corrupted the canonical ${field} field`);
  }
  return value as T;
};

/**
 * Records the review set aside on a completed paper: the run summary
 * in `review_details.set_aside`, or null when the review set nothing aside.
 * Stopped papers keep their own review details and have no such summary.
 */
export const readBatchCurationHandoffNotice = (
  status: DocumentStatus,
  reviewDetails: unknown,
): CurationHandoffRowNotice | null => {
  if (status !== 'completed' || !isRecord(reviewDetails)) return null;
  const handoff = reviewDetails.curation_handoff;
  if (!isRecord(handoff)) return null;
  if (handoff.status !== 'failed' && handoff.status !== 'skipped') return null;
  const reason = typeof handoff.reason === 'string' && handoff.reason.trim()
    ? handoff.reason.trim()
    : (handoff.status === 'skipped'
      ? 'No extracted records available for Review & Curate'
      : 'Could not prepare a Review & Curate session for this paper.');
  return { status: handoff.status, reason };
};

export const readBatchSetAside = (
  status: DocumentStatus,
  reviewDetails: unknown,
  documentId: string,
): FlowSetAsideSummary | null => {
  if (status !== 'completed' || reviewDetails === null || reviewDetails === undefined) return null;
  if (typeof reviewDetails !== 'object') {
    throw new Error(`Batch document ${documentId} has corrupted review details`);
  }
  const summary = (reviewDetails as Record<string, unknown>).set_aside;
  if (summary === null || summary === undefined) return null;
  if (!isFlowSetAsideSummary(summary)) {
    throw new Error(`Batch document ${documentId} has a corrupted set-aside summary`);
  }
  return summary;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isBatchOutputBranch(value: unknown): value is BatchOutputBranch {
  if (!isRecord(value)) return false;

  const optionalString = (field: unknown) => field === undefined || typeof field === 'string';
  const output = value.output;
  if (output != null && !(isRecord(output)
    && optionalString(output.type)
    && optionalString(output.extraction_outcome)
    && optionalString(output.formatter_node_id))) {
    return false;
  }
  return typeof value.source_node_id === 'string'
    && typeof value.output_node_id === 'string'
    && (value.status === 'completed' || value.status === 'missing')
    && optionalString(value.formatter_label)
    && optionalString(value.source_label)
    && optionalString(value.failure_reason);
}

export interface BatchDocument {
  id: string;
  document_id: string;
  title: string;
  status: DocumentStatus;
  selected_file_ids?: string[] | null;
  files_read?: BatchFileRead[] | null;
  pending_supplements?: PendingSupplement[];
  extraction_pending_supplements?: PendingSupplement[];
  skip_reason?: string | null;
  result_files: BatchResultFile[];
  output_status?: 'complete' | 'partial' | 'none' | 'failed';
  output_branches?: BatchOutputBranch[];
  error_message?: string;
  processing_time_ms?: number;
  trace_id?: string;  // Langfuse trace ID for debugging
  adapter_keys?: string[];
  extraction_result_ids?: string[];
  extraction_result_refs?: Array<Record<string, unknown>>;
  flow_run_id?: string;
  origin_session_id?: string;
  review_session_ids: string[];
  set_aside: FlowSetAsideSummary | null;
  curation_handoff_notice?: CurationHandoffRowNotice | null;
}

export function mapBatchDocument(doc: BatchDocumentResponse): BatchDocument {
  return {
    id: doc.id,
    document_id: doc.document_id,
    title: doc.document_title || `Document ${doc.position + 1}`,
    status: doc.status,
    selected_file_ids: parseOptionalSelectedFileIds(doc.selected_file_ids, `Batch document ${doc.document_id}`) ?? null,
    files_read: parseOptionalFilesRead(doc.files_read, `Batch document ${doc.document_id}`) ?? null,
    pending_supplements: parsePendingSupplements(doc.pending_supplements),
    extraction_pending_supplements: parsePendingSupplements(doc.extraction_pending_supplements),
    skip_reason: parseOptionalSkipReason(doc.skip_reason, `Batch document ${doc.document_id}`) ?? null,
    result_files: doc.result_files,
    output_status: doc.output_status,
    output_branches: doc.output_branches,
    error_message: doc.error_message,
    processing_time_ms: doc.processing_time_ms,
    trace_id: doc.trace_id,
    adapter_keys: doc.adapter_keys,
    extraction_result_ids: doc.extraction_result_ids,
    extraction_result_refs: doc.extraction_result_refs,
    flow_run_id: doc.flow_run_id,
    origin_session_id: doc.origin_session_id,
    review_session_ids: Array.isArray(doc.review_session_ids) ? doc.review_session_ids : [],
    set_aside: readBatchSetAside(doc.status, doc.review_details, doc.document_id),
    curation_handoff_notice: readBatchCurationHandoffNotice(doc.status, doc.review_details),
  };
}

const BATCH_LIFECYCLE_STATUSES = ['pending', 'running', 'completed', 'cancelled'] as const;

export function parseCreatedBatchResponse(value: unknown): BatchResponse {
  if (!isRecord(value)) {
    throw new Error('Batch creation response omitted required batch details');
  }
  const id = requireBatchEventString(value.id, 'id', 'Batch creation response');
  const flowId = requireBatchEventString(value.flow_id, 'flow_id', 'Batch creation response');
  const status = requireBatchEventEnum(value.status, BATCH_LIFECYCLE_STATUSES, 'status', 'Batch creation response');
  if (!Array.isArray(value.documents)) {
    throw new Error('Batch creation response omitted or corrupted the canonical documents field');
  }
  const documents: BatchDocumentResponse[] = value.documents.map((rawDoc, index) => {
    const rowContext = `Batch creation response document[${index}]`;
    if (!isRecord(rawDoc)) {
      throw new Error(`${rowContext} must be an object`);
    }
    const rowId = requireBatchEventString(rawDoc.id, 'id', rowContext);
    const rowDocumentId = requireBatchEventString(rawDoc.document_id, 'document_id', rowContext);
    const rowPosition = requireBatchEventNumber(rawDoc.position, 'position', rowContext);
    const rowStatus = requireBatchEventEnum(rawDoc.status, DOCUMENT_STATUSES, 'status', rowContext);
    const rowResultFiles = requireBatchResultFiles(rawDoc.result_files, rowDocumentId);
    if (
      rawDoc.output_branches !== undefined
      && !(Array.isArray(rawDoc.output_branches) && rawDoc.output_branches.every(isBatchOutputBranch))
    ) {
      throw new Error(`${rowContext} has corrupted output_branches`);
    }
    return {
      ...(rawDoc as unknown as BatchDocumentResponse),
      id: rowId,
      document_id: rowDocumentId,
      position: rowPosition,
      status: rowStatus,
      result_files: rowResultFiles,
    };
  });
  const totalDocuments = requireBatchEventNumber(value.total_documents, 'total_documents', 'Batch creation response');
  const completedDocuments = requireBatchEventNumber(value.completed_documents, 'completed_documents', 'Batch creation response');
  const failedDocuments = requireBatchEventNumber(value.failed_documents, 'failed_documents', 'Batch creation response');
  const skippedDocuments = requireBatchEventNumber(value.skipped_documents, 'skipped_documents', 'Batch creation response');
  const reviewPendingDocuments = requireBatchEventNumber(value.review_pending_documents, 'review_pending_documents', 'Batch creation response');
  const reviewExhaustedDocuments = requireBatchEventNumber(value.review_exhausted_documents, 'review_exhausted_documents', 'Batch creation response');
  const interruptedDocuments = requireBatchEventNumber(value.interrupted_documents, 'interrupted_documents', 'Batch creation response');
  return {
    ...(value as unknown as BatchResponse),
    id,
    flow_id: flowId,
    status,
    total_documents: totalDocuments,
    completed_documents: completedDocuments,
    failed_documents: failedDocuments,
    skipped_documents: skippedDocuments,
    review_pending_documents: reviewPendingDocuments,
    review_exhausted_documents: reviewExhaustedDocuments,
    interrupted_documents: interruptedDocuments,
    documents,
  };
}

function applyDocumentProvenance(
  documents: BatchDocument[],
  provenance: Record<string, BatchDocumentProvenance> | undefined,
): BatchDocument[] {
  if (!provenance) return documents;
  return documents.map((doc) => {
    const entry = provenance[doc.document_id];
    if (!entry) return doc;
    return {
      ...doc,
      status: entry.status,
      selected_file_ids: Object.prototype.hasOwnProperty.call(entry, 'selected_file_ids')
        ? entry.selected_file_ids
        : doc.selected_file_ids,
      files_read: Object.prototype.hasOwnProperty.call(entry, 'files_read')
        ? entry.files_read
        : doc.files_read,
      skip_reason: Object.prototype.hasOwnProperty.call(entry, 'skip_reason')
        ? entry.skip_reason
        : doc.skip_reason,
    };
  });
}

interface SetupDocumentFilesState {
  status: 'loading' | 'ready' | 'error';
  files: ViewerFile[];
  readyFiles: ViewerFile[];
  pendingSupplements: PendingSupplement[];
  error: string | null;
}

type StatusPillTone = 'neutral' | 'primary' | 'success' | 'warning' | 'error';

const getStatusPillColors = (theme: Theme, tone: StatusPillTone) => {
  const isDark = theme.palette.mode === 'dark';
  if (tone === 'neutral') {
    return {
      dot: theme.palette.text.secondary,
      text: theme.palette.text.secondary,
      bg: alpha(theme.palette.text.primary, isDark ? 0.08 : 0.05),
      border: theme.palette.divider,
    };
  }
  const paletteColor = theme.palette[tone];
  return {
    dot: paletteColor.main,
    text: isDark ? paletteColor.light : paletteColor.dark,
    bg: alpha(paletteColor.main, isDark ? 0.14 : 0.1),
    border: alpha(paletteColor.main, 0.3),
  };
};

interface StatusPillProps {
  tone: StatusPillTone;
  label: string;
  pulse?: boolean;
  'data-testid'?: string;
}

const StatusPill: React.FC<StatusPillProps> = ({
  tone,
  label,
  pulse = false,
  'data-testid': dataTestId,
}) => {
  const theme = useTheme();
  const colors = getStatusPillColors(theme, tone);

  return (
    <Box
      component="span"
      data-testid={dataTestId}
      sx={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 0.75,
        height: 24,
        px: 1.25,
        borderRadius: '999px',
        border: `1px solid ${colors.border}`,
        backgroundColor: colors.bg,
        color: colors.text,
        fontSize: '0.75rem',
        fontWeight: 500,
        lineHeight: 1,
        whiteSpace: 'nowrap',
        cursor: 'default',
        userSelect: 'none',
        flexShrink: 0,
      }}
    >
      <Box
        component="span"
        aria-hidden
        sx={{
          width: 6,
          height: 6,
          borderRadius: '50%',
          backgroundColor: colors.dot,
          flexShrink: 0,
          ...(pulse
            ? {
                '@keyframes batchStatusPulse': {
                  '0%, 100%': { opacity: 1, transform: 'scale(1)' },
                  '50%': { opacity: 0.45, transform: 'scale(0.85)' },
                },
                animation: 'batchStatusPulse 1.6s ease-in-out infinite',
                '@media (prefers-reduced-motion: reduce)': {
                  animation: 'none',
                },
              }
            : {}),
        }}
      />
      <span>{label}</span>
    </Box>
  );
};

interface BatchState {
  status: BatchStatus;
  documents: BatchDocument[];
  selectedFlowId: string | null;
  selectedFlowName: string | null;
  flowValidation: BatchValidationResponse | null;
  completedCount: number;
  failedCount: number;
  skippedCount: number;
  reviewPendingCount: number;
  reviewExhaustedCount: number;
  interruptedCount: number;
  totalCount: number;
}

function formatFlowCapabilities(validation: BatchValidationResponse): string {
  const hasFileOutput = Boolean(validation.has_file_output);
  const hasCurationHandoff = Boolean(validation.has_curation_handoff);
  if (hasFileOutput && hasCurationHandoff) {
    return 'PDF input · File output + Review & Curate';
  }
  if (hasCurationHandoff) {
    return 'PDF input · Review & Curate';
  }
  return 'PDF input · File output';
}

function hasSendableExtractedRecords(doc: BatchDocument): boolean {
  if (doc.status !== 'completed' || doc.review_session_ids.length > 0) {
    return false;
  }
  const refs = doc.extraction_result_refs ?? [];
  if (refs.length > 0) {
    const hasNumericCounts = refs.some((ref) => typeof ref.candidate_count === 'number');
    if (hasNumericCounts) {
      return refs.some((ref) => typeof ref.candidate_count === 'number' && ref.candidate_count > 0);
    }
    return true;
  }
  return (doc.extraction_result_ids?.length ?? 0) > 0;
}

interface CurationHandoffRowNotice {
  status: 'failed' | 'skipped';
  reason: string;
}

interface BatchCurationSendSummaryAlert {
  severity: 'warning' | 'info';
  message: string;
}

function buildBatchCurationSendSummaryAlert(
  payload: BatchCurationSessionsResponse,
): BatchCurationSendSummaryAlert | null {
  if (payload.failed_count === 0 && payload.skipped_count === 0) {
    return null;
  }
  const parts: string[] = [];
  if (payload.created_count > 0) {
    parts.push(`${payload.created_count} sent to Review & Curate`);
  }
  if (payload.reused_count > 0) {
    parts.push(`${payload.reused_count} already in Review & Curate`);
  }
  if (payload.skipped_count > 0) {
    const skippedReasons = new Set(
      payload.documents
        .filter((item) => item.status === 'skipped' && item.reason)
        .map((item) => item.reason!.trim()),
    );
    const onlyNoRecords =
      skippedReasons.size === 1
      && [...skippedReasons][0].toLowerCase().includes('no extracted records');
    parts.push(
      onlyNoRecords
        ? `${payload.skipped_count} skipped (no extracted records)`
        : `${payload.skipped_count} skipped`,
    );
  }
  if (payload.failed_count > 0) {
    parts.push(`${payload.failed_count} failed`);
  }
  return {
    severity: payload.failed_count > 0 ? 'warning' : 'info',
    message: `${parts.join(' · ')} — see row details`,
  };
}

function buildCurationHandoffSummaryFromDocuments(
  documents: BatchDocument[],
  noticeOverrides: Record<string, CurationHandoffRowNotice>,
): BatchCurationSendSummaryAlert | null {
  let readyPapers = 0;
  let skippedCount = 0;
  let failedCount = 0;
  const skippedReasons = new Set<string>();

  for (const doc of documents) {
    if (doc.review_session_ids.length > 0) {
      readyPapers += 1;
      continue;
    }
    const notice = noticeOverrides[doc.document_id] ?? doc.curation_handoff_notice ?? null;
    if (!notice) continue;
    if (notice.status === 'failed') {
      failedCount += 1;
    } else if (notice.status === 'skipped') {
      skippedCount += 1;
      skippedReasons.add(notice.reason.trim());
    }
  }

  if (failedCount === 0 && skippedCount === 0) {
    return null;
  }

  const parts: string[] = [];
  if (readyPapers > 0) {
    parts.push(`${readyPapers} ready in Review & Curate`);
  }
  if (skippedCount > 0) {
    const onlyNoRecords =
      skippedReasons.size === 1
      && [...skippedReasons][0].toLowerCase().includes('no extracted records');
    parts.push(
      onlyNoRecords
        ? `${skippedCount} skipped (no extracted records)`
        : `${skippedCount} skipped`,
    );
  }
  if (failedCount > 0) {
    parts.push(`${failedCount} failed`);
  }
  return {
    severity: failedCount > 0 ? 'warning' : 'info',
    message: `${parts.join(' · ')} — see row details`,
  };
}

const BatchPage: React.FC = () => {
  const theme = useTheme();
  const location = useLocation();
  const navigate = useNavigate();
  const { user } = useAuth();
  const queryClient = useContext(QueryClientContext);
  const invalidateCurationQueries = useCallback(() => {
    if (!queryClient) return;
    void queryClient.invalidateQueries({ queryKey: ['curation-session-list'] });
    void queryClient.invalidateQueries({ queryKey: ['curation-session-stats'] });
    void queryClient.invalidateQueries({ queryKey: ['curation-flow-run-list'] });
    void queryClient.invalidateQueries({ queryKey: ['curation-flow-run-sessions'] });
    void queryClient.invalidateQueries({ queryKey: ['curation-next-session'] });
  }, [queryClient]);

  // Get selected documents from navigation state
  const selectedDocuments: { id: string; title: string }[] = location.state?.selectedDocuments || [];

  // Batch state
  const [batchState, setBatchState] = useState<BatchState>({
    status: 'setup',
    documents: selectedDocuments.map((doc, index) => ({
      id: `bd-${index}`,
      document_id: doc.id,
      title: doc.title,
      status: 'pending',
      selected_file_ids: null,
      files_read: null,
      skip_reason: null,
      result_files: [],
      review_session_ids: [],
      set_aside: null,
    })),
    selectedFlowId: null,
    selectedFlowName: null,
    flowValidation: null,
    completedCount: 0,
    failedCount: 0,
    skippedCount: 0,
    reviewPendingCount: 0, reviewExhaustedCount: 0, interruptedCount: 0,
    totalCount: selectedDocuments.length,
  });

  // Collapsible Audit Log right drawer: open by default while running, collapsed on Setup/Completed
  const [auditDrawerOpen, setAuditDrawerOpen] = useState(false);
  const prevBatchStatusRef = useRef<BatchStatus>(batchState.status);
  useEffect(() => {
    if (prevBatchStatusRef.current !== batchState.status) {
      prevBatchStatusRef.current = batchState.status;
      setAuditDrawerOpen(batchState.status === 'running');
    }
  }, [batchState.status]);

  // Keep latest hydrated documents available to SSE audit handlers without tearing down EventSource
  const batchDocumentsRef = useRef<BatchDocument[]>(batchState.documents);
  batchDocumentsRef.current = batchState.documents;

  // Per-paper ready files & Reading selection state in Batch Setup
  const [filesByDocId, setFilesByDocId] = useState<Record<string, SetupDocumentFilesState>>({});
  const [unconfirmedRefreshDocIds, setUnconfirmedRefreshDocIds] = useState<Set<string>>(() => new Set());
  const [selectedFileIdsByDocId, setSelectedFileIdsByDocId] = useState<Record<string, string[]>>({});
  const [clearedBySupplementsOnlyDocIds, setClearedBySupplementsOnlyDocIds] = useState<Set<string>>(() => new Set());
  const [activeReadingShortcut, setActiveReadingShortcut] = useState<BatchReadingShortcut | null>('all');
  const defaultReadingShortcutRef = useRef<BatchReadingShortcut>('all');
  const shortcutByDocIdRef = useRef<Record<string, BatchReadingShortcut>>({});
  const customizedDocIdsRef = useRef<Set<string>>(new Set());
  const trailingBackgroundFetchDocIdsRef = useRef<Set<string>>(new Set());
  const refreshSignalSeqByDocIdRef = useRef<Record<string, number>>({});
  const [isStartingBatch, setIsStartingBatch] = useState(false);
  const [sendToCuration, setSendToCuration] = useState(false);
  const [isSendingBatchToCuration, setIsSendingBatchToCuration] = useState(false);
  const [sendingCurationDocIds, setSendingCurationDocIds] = useState<Set<string>>(() => new Set());
  const [curationHandoffNoticeByDocId, setCurationHandoffNoticeByDocId] = useState<
    Record<string, CurationHandoffRowNotice>
  >({});
  const [batchCurationSendSummary, setBatchCurationSendSummary] = useState<
    BatchCurationSendSummaryAlert | null
  >(null);
  const [dismissedDerivedCurationSummaryKey, setDismissedDerivedCurationSummaryKey] = useState<
    string | null
  >(null);

  // Track in-flight flow validation requests so rapid flow switching ignores stale responses
  const validationRequestSeqRef = useRef(0);

  // Track in-flight Recent Batch detail fetches so Start Batch / Start New Batch / unmount supersede stale responses
  const recentBatchRequestSeqRef = useRef(0);
  const recentBatchAbortControllerRef = useRef<AbortController | null>(null);
  const suppressAutoResumeRef = useRef(false);
  const invalidatePendingRecentBatchRequest = useCallback(() => {
    recentBatchRequestSeqRef.current += 1;
    recentBatchAbortControllerRef.current?.abort();
    recentBatchAbortControllerRef.current = null;
  }, []);

  // Expanded "Read:" provenance rows keyed by batch document ID
  const [expandedReadDocIds, setExpandedReadDocIds] = useState<Record<string, boolean>>({});
  const toggleExpandedFilesRead = useCallback((batchDocId: string) => {
    setExpandedReadDocIds((prev) => ({ ...prev, [batchDocId]: !prev[batchDocId] }));
  }, []);

  // Sync setup documents when navigating back to /batch with updated selection state
  const lastLocationKeyRef = useRef(location.key);
  useEffect(() => {
    if (location.key === lastLocationKeyRef.current) {
      return;
    }
    lastLocationKeyRef.current = location.key;
    const incoming: { id: string; title: string }[] | undefined = location.state?.selectedDocuments;
    if (!incoming || batchState.status !== 'setup') {
      return;
    }
    setBatchState((prev) => ({
      ...prev,
      documents: incoming.map((doc, index) => ({
        id: `bd-${index}`,
        document_id: doc.id,
        title: doc.title,
        status: 'pending',
        selected_file_ids: null,
        files_read: null,
        skip_reason: null,
        result_files: [],
        review_session_ids: [],
        set_aside: null,
      })),
      totalCount: incoming.length,
    }));
  }, [location.key, location.state, batchState.status]);

  // Fetch ready files for all selected papers when entering Batch Setup
  const fileFetchControllersRef = useRef<Map<string, AbortController>>(new Map());
  const requestedFileDocIdsRef = useRef<Set<string>>(new Set());
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    const controllers = fileFetchControllersRef.current;
    const requestedIds = requestedFileDocIdsRef.current;
    const trailingBackgroundIds = trailingBackgroundFetchDocIdsRef.current;
    return () => {
      isMountedRef.current = false;
      for (const controller of controllers.values()) {
        controller.abort();
      }
      controllers.clear();
      requestedIds.clear();
      trailingBackgroundIds.clear();
      invalidatePendingRecentBatchRequest();
    };
  }, [invalidatePendingRecentBatchRequest]);

  const loadDocumentFiles = useCallback(async (
    docId: string,
    options?: { background?: boolean; fromRefreshSignal?: boolean },
  ) => {
    const background = Boolean(options?.background);
    const fromRefreshSignal = Boolean(options?.fromRefreshSignal);
    if (fromRefreshSignal) {
      refreshSignalSeqByDocIdRef.current[docId] = (refreshSignalSeqByDocIdRef.current[docId] ?? 0) + 1;
      setUnconfirmedRefreshDocIds((prev) => {
        if (prev.has(docId)) return prev;
        const next = new Set(prev);
        next.add(docId);
        return next;
      });
    }
    const existingController = fileFetchControllersRef.current.get(docId);
    if (existingController) {
      if (background) {
        // Queue one trailing background refresh so an admission/completion signal
        // arriving during an in-flight GET is never lost.
        trailingBackgroundFetchDocIdsRef.current.add(docId);
        return;
      }
      trailingBackgroundFetchDocIdsRef.current.delete(docId);
      existingController.abort();
    }
    const controller = new AbortController();
    fileFetchControllersRef.current.set(docId, controller);
    const requestSignalSeq = refreshSignalSeqByDocIdRef.current[docId] ?? 0;

    if (!background) {
      setFilesByDocId((prev) => ({
        ...prev,
        [docId]: {
          status: 'loading',
          files: prev[docId]?.files ?? [],
          readyFiles: prev[docId]?.readyFiles ?? [],
          pendingSupplements: prev[docId]?.pendingSupplements ?? [],
          error: null,
        },
      }));
    }

    try {
      const payload = await fetchViewerFiles(docId, controller.signal);
      if (!isMountedRef.current || controller.signal.aborted) {
        return;
      }
      const readyFiles = getReadyViewerFiles(payload.files);
      const pendingSupplements = payload.pending_supplements ?? [];
      setFilesByDocId((prev) => ({
        ...prev,
        [docId]: {
          status: 'ready',
          files: payload.files,
          readyFiles,
          pendingSupplements,
          error: null,
        },
      }));
      // Clear the unconfirmed refresh marker ONLY if no newer refresh signal arrived
      // after this GET started.
      if ((refreshSignalSeqByDocIdRef.current[docId] ?? 0) <= requestSignalSeq) {
        setUnconfirmedRefreshDocIds((prev) => {
          if (!prev.has(docId)) return prev;
          const next = new Set(prev);
          next.delete(docId);
          return next;
        });
      }
      const docShortcut = shortcutByDocIdRef.current[docId] ?? defaultReadingShortcutRef.current;
      const isCustomized = customizedDocIdsRef.current.has(docId);
      setSelectedFileIdsByDocId((prev) => {
        if (!isCustomized) {
          return {
            ...prev,
            [docId]: selectFileIdsForShortcut(readyFiles, docShortcut),
          };
        }
        return {
          ...prev,
          [docId]: reconcileSelectedFileIds(readyFiles, prev[docId]),
        };
      });
      if (!isCustomized && docShortcut === 'supplements_only') {
        const nextIds = selectFileIdsForShortcut(readyFiles, 'supplements_only');
        setClearedBySupplementsOnlyDocIds((prev) => {
          const shouldBeCleared = nextIds.length === 0;
          if (shouldBeCleared === prev.has(docId)) {
            return prev;
          }
          const next = new Set(prev);
          if (shouldBeCleared) {
            next.add(docId);
          } else {
            next.delete(docId);
          }
          return next;
        });
      }
    } catch (error) {
      if (!isMountedRef.current || controller.signal.aborted) {
        return;
      }
      console.error(`Failed to load files for document ${docId}:`, error);
      setFilesByDocId((prev) => {
        if (background && prev[docId]?.status === 'ready') {
          // Preserve loaded files and pending warnings across transient poll errors.
          return prev;
        }
        return {
          ...prev,
          [docId]: {
            status: 'error',
            files: [],
            readyFiles: [],
            pendingSupplements: [],
            error: error instanceof Error ? error.message : 'Failed to load paper files',
          },
        };
      });
    } finally {
      if (fileFetchControllersRef.current.get(docId) === controller) {
        fileFetchControllersRef.current.delete(docId);
        if (
          trailingBackgroundFetchDocIdsRef.current.delete(docId)
          && isMountedRef.current
          && requestedFileDocIdsRef.current.has(docId)
        ) {
          void loadDocumentFiles(docId, { background: true });
        }
      }
    }
  }, []);

  const setupDocIdsKey = batchState.status === 'setup'
    ? batchState.documents.map((doc) => doc.document_id).join('\0')
    : '';

  useEffect(() => {
    if (batchState.status !== 'setup') {
      for (const controller of fileFetchControllersRef.current.values()) {
        controller.abort();
      }
      fileFetchControllersRef.current.clear();
      requestedFileDocIdsRef.current.clear();
      trailingBackgroundFetchDocIdsRef.current.clear();
      customizedDocIdsRef.current.clear();
      shortcutByDocIdRef.current = {};
      defaultReadingShortcutRef.current = 'all';
      refreshSignalSeqByDocIdRef.current = {};
      setUnconfirmedRefreshDocIds(new Set());
      return;
    }

    const currentIds = setupDocIdsKey ? setupDocIdsKey.split('\0') : [];
    const currentSet = new Set(currentIds);

    for (const [docId, controller] of fileFetchControllersRef.current.entries()) {
      if (!currentSet.has(docId)) {
        controller.abort();
        fileFetchControllersRef.current.delete(docId);
      }
    }
    for (const docId of Array.from(requestedFileDocIdsRef.current)) {
      if (!currentSet.has(docId)) {
        requestedFileDocIdsRef.current.delete(docId);
      }
    }
    for (const docId of Array.from(trailingBackgroundFetchDocIdsRef.current)) {
      if (!currentSet.has(docId)) {
        trailingBackgroundFetchDocIdsRef.current.delete(docId);
      }
    }
    for (const docId of Array.from(customizedDocIdsRef.current)) {
      if (!currentSet.has(docId)) {
        customizedDocIdsRef.current.delete(docId);
      }
    }
    for (const docId of Object.keys(shortcutByDocIdRef.current)) {
      if (!currentSet.has(docId)) {
        delete shortcutByDocIdRef.current[docId];
      }
    }
    for (const docId of Object.keys(refreshSignalSeqByDocIdRef.current)) {
      if (!currentSet.has(docId)) {
        delete refreshSignalSeqByDocIdRef.current[docId];
      }
    }
    setUnconfirmedRefreshDocIds((prev) => {
      let changed = false;
      const next = new Set<string>();
      for (const docId of prev) {
        if (currentSet.has(docId)) {
          next.add(docId);
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });

    for (const docId of currentIds) {
      if (!customizedDocIdsRef.current.has(docId) && !(docId in shortcutByDocIdRef.current)) {
        shortcutByDocIdRef.current[docId] = defaultReadingShortcutRef.current;
      }
    }

    setFilesByDocId((prev) => {
      const next: Record<string, SetupDocumentFilesState> = {};
      let changed = false;
      for (const [docId, entry] of Object.entries(prev)) {
        if (currentSet.has(docId)) {
          next[docId] = entry;
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });

    setSelectedFileIdsByDocId((prev) => {
      const next: Record<string, string[]> = {};
      let changed = false;
      for (const [docId, ids] of Object.entries(prev)) {
        if (currentSet.has(docId)) {
          next[docId] = ids;
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });

    setClearedBySupplementsOnlyDocIds((prev) => {
      const next = new Set<string>();
      let changed = false;
      for (const docId of prev) {
        if (currentSet.has(docId)) {
          next.add(docId);
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });

    for (const docId of currentIds) {
      if (!requestedFileDocIdsRef.current.has(docId)) {
        requestedFileDocIdsRef.current.add(docId);
        void loadDocumentFiles(docId);
      }
    }
  }, [batchState.status, setupDocIdsKey, loadDocumentFiles]);

  const handleDocumentReadingChange = useCallback((docId: string, nextSelectedIds: string[]) => {
    customizedDocIdsRef.current.add(docId);
    delete shortcutByDocIdRef.current[docId];
    defaultReadingShortcutRef.current = 'all';
    setActiveReadingShortcut(null);
    setSelectedFileIdsByDocId((prev) => ({
      ...prev,
      [docId]: nextSelectedIds,
    }));
    setClearedBySupplementsOnlyDocIds((prev) => {
      if (!prev.has(docId)) return prev;
      const next = new Set(prev);
      next.delete(docId);
      return next;
    });
  }, []);

  const handleApplyReadingShortcut = useCallback((shortcut: BatchReadingShortcut) => {
    const nextSelections: Record<string, string[]> = {};
    const nextClearedBySupplementsOnly = new Set<string>();
    const nextShortcutsByDoc: Record<string, BatchReadingShortcut> = {};

    for (const doc of batchState.documents) {
      const fileState = filesByDocId[doc.document_id];
      const readyFiles = fileState?.status === 'ready' ? fileState.readyFiles : [];
      const nextIds = selectFileIdsForShortcut(readyFiles, shortcut);
      nextSelections[doc.document_id] = nextIds;
      nextShortcutsByDoc[doc.document_id] = shortcut;
      if (shortcut === 'supplements_only' && nextIds.length === 0) {
        nextClearedBySupplementsOnly.add(doc.document_id);
      }
    }

    customizedDocIdsRef.current.clear();
    defaultReadingShortcutRef.current = shortcut;
    shortcutByDocIdRef.current = nextShortcutsByDoc;
    setActiveReadingShortcut(shortcut);
    setSelectedFileIdsByDocId(nextSelections);
    setClearedBySupplementsOnlyDocIds(nextClearedBySupplementsOnly);
  }, [batchState.documents, filesByDocId]);

  // Available flows
  const [flows, setFlows] = useState<FlowSummaryResponse[]>([]);
  const [loadingFlows, setLoadingFlows] = useState(true);
  const [flowLoadError, setFlowLoadError] = useState<string | null>(null);

  // Recent batches
  const [recentBatches, setRecentBatches] = useState<BatchSummary[]>([]);
  const [loadingRecentBatches, setLoadingRecentBatches] = useState(true);

  // Audit events - with localStorage persistence
  const [auditEvents, setAuditEvents] = useState<AuditEvent[]>([]);

  const auditEventsRef = useRef<AuditEvent[]>([]);
  const replaceAuditEvents = useCallback((events: AuditEvent[]) => {
    auditEventsRef.current = events;
    setAuditEvents(events);
  }, []);

  // Helper to load audit events from localStorage
  const loadAuditEventsFromStorage = (batchId: string): AuditEvent[] => {
    const stored = safeGetJson<Array<AuditEvent & { timestamp: string }>>(
      () => window.localStorage,
      buildBatchAuditStorageKey(batchId),
      {
        owner: 'batch',
        workflowCritical: true,
      },
    );
    if (stored.ok && stored.value) {
      return stored.value.map((e) => ({
        ...e,
        timestamp: new Date(e.timestamp),
      }));
    }
    return [];
  };

  // Helper to clear audit events from localStorage
  const clearAuditEventsFromStorage = (batchId: string) => {
    safeRemoveItem(() => window.localStorage, buildBatchAuditStorageKey(batchId), {
      owner: 'batch',
      workflowCritical: true,
    });
  };

  // Toast notification state
  const [snackbar, setSnackbar] = useState<{
    open: boolean;
    message: string;
    severity: 'success' | 'error' | 'info' | 'warning';
  }>({ open: false, message: '', severity: 'info' });

  // Document actions menu state
  const [menuAnchorEl, setMenuAnchorEl] = useState<null | HTMLElement>(null);
  const [menuDocument, setMenuDocument] = useState<BatchDocument | null>(null);

  // Feedback dialog state
  const [feedbackDialogOpen, setFeedbackDialogOpen] = useState(false);
  const [feedbackDocument, setFeedbackDocument] = useState<BatchDocument | null>(null);

  // Read-only viewer of records the review set aside (one paper or all of them)
  const [setAsideViewer, setSetAsideViewer] = useState<{ open: boolean; documents: BatchDocument[] }>({
    open: false,
    documents: [],
  });
  const openSetAsideViewer = (documents: BatchDocument[]) => setSetAsideViewer({ open: true, documents });

  // Load available flows
  useEffect(() => {
    let isActive = true;

    const fetchFlows = async () => {
      try {
        const data = await listFlows();
        if (isActive) {
          setFlows(data.flows);
          setFlowLoadError(null);
        }
      } catch (error) {
        console.error('Failed to load flows:', error);
        if (isActive) {
          setFlows([]);
          setFlowLoadError(error instanceof Error ? error.message : 'Failed to load flows');
        }
      } finally {
        if (isActive) {
          setLoadingFlows(false);
        }
      }
    };
    fetchFlows();

    return () => {
      isActive = false;
    };
  }, []);

  // Track if we've already auto-resumed a batch (to prevent re-triggering)
  const [hasAutoResumed, setHasAutoResumed] = useState(false);

  const [activeSummaries, setActiveSummaries] = useState<BatchSummary[]>([]);

  // Load recent batches
  useEffect(() => {
    const fetchRecentBatches = async () => {
      try {
        const response = await fetch('/api/batches', {
          credentials: 'include',
        });
        if (response.ok) {
          const data: BatchListResponse = await response.json();
          setRecentBatches(data.batches.slice(0, 5));
        }
        const activeResponse = await fetch('/api/batches?status=active', { credentials: 'include' });
        if (activeResponse.ok) {
          const data: BatchListResponse = await activeResponse.json();
          setActiveSummaries(data.batches);
        }
      } catch (error) {
        console.error('Failed to load recent batches:', error);
      } finally {
        setLoadingRecentBatches(false);
      }
    };
    fetchRecentBatches();
  }, []);

  // Validate flow when selected
  const handleFlowChange = async (flowId: string) => {
    if (isStartingBatch) {
      return;
    }
    const requestSeq = ++validationRequestSeqRef.current;
    setSendToCuration(false);
    setBatchState(prev => ({
      ...prev,
      selectedFlowId: flowId,
      selectedFlowName: flows.find((f) => f.id === flowId)?.name ?? null,
      flowValidation: null,
    }));

    if (flowId) {
      try {
        const response = await fetch(`/api/flows/${flowId}/validate-batch`, {
          method: 'GET',
          credentials: 'include',
        });
        if (!isMountedRef.current || requestSeq !== validationRequestSeqRef.current) {
          return;
        }
        if (response.ok) {
          const validation = await response.json();
          if (!isMountedRef.current || requestSeq !== validationRequestSeqRef.current) {
            return;
          }
          setBatchState(prev => ({
            ...prev,
            flowValidation: validation,
          }));
        } else {
          const errorPayload = await response.json().catch(() => null);
          if (!isMountedRef.current || requestSeq !== validationRequestSeqRef.current) {
            return;
          }
          const errors = extractBatchApiErrorMessages(
            errorPayload,
            `Failed to validate flow (HTTP ${response.status})`,
          );
          setBatchState(prev => ({
            ...prev,
            flowValidation: { valid: false, errors },
          }));
        }
      } catch (error) {
        if (!isMountedRef.current || requestSeq !== validationRequestSeqRef.current) {
          return;
        }
        console.error('Failed to validate flow:', error);
        setBatchState(prev => ({
          ...prev,
          flowValidation: { valid: false, errors: ['Failed to validate flow'] },
        }));
      }
    }
  };

  const [activeBatchId, setActiveBatchId] = useState<string | null>(null);
  const activeBatchIdRef = useRef<string | null>(null);
  activeBatchIdRef.current = activeBatchId;

  const addAuditEvent = useCallback((event: Omit<AuditEvent, 'id'>, snapshotId?: string) => {
    const previous = auditEventsRef.current;
    if (snapshotId && previous.some(entry => entry.id === snapshotId)) return;
    const updated = [...previous, { ...event, id: snapshotId ?? generateAuditEventId('batch-audit') }];
    replaceAuditEvents(updated);
    safeSetJson(() => window.localStorage, buildBatchAuditStorageKey(event.sessionId), updated, {
      owner: 'batch',
      workflowCritical: true,
    });
  }, [replaceAuditEvents]);

  const runPendingRefreshInFlightRef = useRef<boolean>(false);
  const runPendingRefreshTrailingBatchIdRef = useRef<string | null>(null);
  const runRefreshSignalSeqByBatchRef = useRef<Record<string, number>>({});
  const [unconfirmedRunRefreshBatchId, setUnconfirmedRunRefreshBatchId] = useState<string | null>(null);

  const refreshBatchPendingSupplements = useCallback(async (
    batchId: string,
    options?: { fromRefreshSignal?: boolean },
  ) => {
    if (options?.fromRefreshSignal) {
      runRefreshSignalSeqByBatchRef.current[batchId] = (runRefreshSignalSeqByBatchRef.current[batchId] ?? 0) + 1;
      setUnconfirmedRunRefreshBatchId(batchId);
    }
    if (runPendingRefreshInFlightRef.current) {
      runPendingRefreshTrailingBatchIdRef.current = batchId;
      return;
    }
    runPendingRefreshInFlightRef.current = true;
    const requestSignalSeq = runRefreshSignalSeqByBatchRef.current[batchId] ?? 0;
    try {
      const res = await fetch(`/api/batches/${batchId}`, { credentials: 'include' });
      if (!res.ok || !isMountedRef.current || activeBatchIdRef.current !== batchId) {
        return;
      }
      const payload = await res.json();
      const docs = Array.isArray(payload?.documents) ? payload.documents : null;
      if (!docs) {
        return;
      }
      const pendingByDocId = new Map<string, {
        pending_supplements: PendingSupplement[];
        extraction_pending_supplements: PendingSupplement[];
      }>();
      for (const item of docs) {
        if (!item || typeof item.document_id !== 'string') continue;
        pendingByDocId.set(item.document_id, {
          pending_supplements: parsePendingSupplements(item.pending_supplements),
          extraction_pending_supplements: parsePendingSupplements(
            item.extraction_pending_supplements,
          ),
        });
      }
      if (pendingByDocId.size === 0 || !isMountedRef.current) {
        return;
      }
      setBatchState((prev) => {
        if (activeBatchIdRef.current !== batchId) return prev;
        return {
          ...prev,
          documents: prev.documents.map((doc) => {
            const refreshed = pendingByDocId.get(doc.document_id);
            if (!refreshed) return doc;
            return {
              ...doc,
              pending_supplements: refreshed.pending_supplements,
              extraction_pending_supplements:
                refreshed.extraction_pending_supplements.length > 0
                  ? refreshed.extraction_pending_supplements
                  : doc.extraction_pending_supplements,
            };
          }),
        };
      });
      if ((runRefreshSignalSeqByBatchRef.current[batchId] ?? 0) <= requestSignalSeq) {
        setUnconfirmedRunRefreshBatchId((prev) => (prev === batchId ? null : prev));
      }
    } catch (error) {
      if (!isMountedRef.current || activeBatchIdRef.current !== batchId) {
        return;
      }
      if (error instanceof ViewerFilesContractError) {
        console.error('Failed to parse batch pending supplements:', error);
        addAuditEvent({
          type: 'SUPERVISOR_ERROR',
          timestamp: new Date(),
          sessionId: batchId,
          details: {
            error: error.message,
            context: 'Batch pending supplements refresh failed',
          },
        });
        setSnackbar({ open: true, message: error.message, severity: 'error' });
      }
    } finally {
      runPendingRefreshInFlightRef.current = false;
      const trailingBatchId = runPendingRefreshTrailingBatchIdRef.current;
      runPendingRefreshTrailingBatchIdRef.current = null;
      if (
        trailingBatchId
        && isMountedRef.current
        && activeBatchIdRef.current === trailingBatchId
      ) {
        void refreshBatchPendingSupplements(trailingBatchId);
      }
    }
  }, [addAuditEvent]);

  useEffect(() => {
    if (batchState.status !== 'running' || !activeBatchId) return;
    const batchId = activeBatchId;

    return subscribeToBatchProgress(batchId, (event, stop) => {
      try {
        const data = JSON.parse(event.data) as BatchStreamEvent;
        requireBatchEventString(data?.type, 'type', 'Batch stream');

        // Handle batch-specific events (from DB polling)
        switch (data.type) {
          case 'BATCH_STATUS': {
            const completedDocuments = requireBatchEventNumber(
              data.completed_documents,
              'completed_documents',
              data.type,
            );
            const failedDocuments = requireBatchEventNumber(
              data.failed_documents,
              'failed_documents',
              data.type,
            );
            const skippedDocuments = requireBatchEventNumber(
              data.skipped_documents,
              'skipped_documents',
              data.type,
            );
            const provenance = parseDocumentProvenanceMap(
              data.document_provenance,
              data.type,
              DOCUMENT_STATUSES,
            );
            const counts = {
              completedCount: completedDocuments,
              failedCount: failedDocuments,
              skippedCount: skippedDocuments,
              reviewPendingCount: requireBatchEventNumber(data.review_pending_documents, 'review_pending_documents', data.type),
              reviewExhaustedCount: requireBatchEventNumber(data.review_exhausted_documents, 'review_exhausted_documents', data.type),
              interruptedCount: requireBatchEventNumber(data.interrupted_documents, 'interrupted_documents', data.type),
            };
            setBatchState(prev => ({
              ...prev,
              ...counts,
              documents: applyDocumentProvenance(prev.documents, provenance),
            }));
            return true; // Accepted the progress snapshot that starts each subscription.
          }

          case 'DOCUMENT_STATUS': {
            const docStatus = requireBatchEventEnum(data.status, DOCUMENT_STATUSES, 'status', data.type);
            const docId = requireBatchEventString(data.document_id, 'document_id', data.type);
            const docPosition = requireBatchEventNumber(data.position, 'position', data.type);
            const docTitle = batchDocumentsRef.current.find((doc) => doc.document_id === docId)?.title
              || `Document ${docPosition + 1}`;
            const resultFiles = requireBatchResultFiles(data.result_files, docId);
            const branches = data.output_branches;
            if (branches !== undefined && !(Array.isArray(branches) && branches.every(isBatchOutputBranch))) {
              throw new Error(`DOCUMENT_STATUS event for ${docId} has corrupted output_branches`);
            }
            const parsedSelectedFileIds = parseOptionalSelectedFileIds(
              data.selected_file_ids,
              `DOCUMENT_STATUS event for ${docId}`,
            );
            const parsedFilesRead = parseOptionalFilesRead(
              data.files_read,
              `DOCUMENT_STATUS event for ${docId}`,
            );
            const parsedSkipReason = parseOptionalSkipReason(
              data.skip_reason,
              `DOCUMENT_STATUS event for ${docId}`,
            );
            const hasExtractionPendingSupplements = Object.prototype.hasOwnProperty.call(
              data,
              'extraction_pending_supplements',
            );
            const parsedExtractionPendingSupplements = hasExtractionPendingSupplements
              ? parsePendingSupplements(data.extraction_pending_supplements)
              : undefined;
            const setAside = readBatchSetAside(docStatus, data.review_details, docId);
            const curationHandoffNotice = Object.prototype.hasOwnProperty.call(data, 'review_details')
              ? readBatchCurationHandoffNotice(docStatus, data.review_details)
              : undefined;

            // Reconnects repeat durable document statuses. Use the same audit ID on replay.
            const batchDocId = requireBatchEventString(data.batch_document_id, 'batch_document_id', data.type);
            const statusAuditId = `batch-document:${batchDocId}:${docStatus}`;
            if (docStatus === 'processing') {
              addAuditEvent({
                type: 'TOOL_START',
                timestamp: new Date(),
                sessionId: batchId,
                details: {
                  toolName: 'batch_document_processor',
                  friendlyName: `Processing: ${docTitle}`,
                  agent: 'Batch Processor',
                },
              }, statusAuditId);
            } else if (docStatus === 'completed') {
              addAuditEvent({
                type: 'TOOL_COMPLETE',
                timestamp: new Date(),
                sessionId: batchId,
                details: {
                  toolName: 'batch_document_processor',
                  friendlyName: `Completed: ${docTitle}`,
                  success: true,
                  agent: 'Batch Processor',
                },
              }, statusAuditId);
              if (setAside) {
                addAuditEvent({
                  type: 'DOMAIN_WARNING',
                  timestamp: new Date(),
                  sessionId: batchId,
                  details: { message: setAsideAuditMessage(docTitle, setAside) },
                }, `${statusAuditId}:set-aside`);
              }
            } else if (docStatus === 'failed') {
              addAuditEvent({
                type: 'TOOL_COMPLETE',
                timestamp: new Date(),
                sessionId: batchId,
                details: {
                  toolName: 'batch_document_processor',
                  friendlyName: `Failed: ${docTitle}`,
                  success: false,
                  error: requireBatchEventString(data.error_message, 'error_message', data.type),
                  agent: 'Batch Processor',
                },
              }, statusAuditId);
            } else if (docStatus === 'skipped') {
              addAuditEvent({
                type: 'TOOL_COMPLETE',
                timestamp: new Date(),
                sessionId: batchId,
                details: {
                  toolName: 'batch_document_processor',
                  friendlyName: `Skipped: ${docTitle} (${parsedSkipReason || DEFAULT_BATCH_SKIP_REASON})`,
                  success: true,
                  agent: 'Batch Processor',
                },
              }, statusAuditId);
            }

            // Update document state separately
            setBatchState(prev => ({
              ...prev,
              documents: prev.documents.map(d => {
                if (d.document_id === docId) {
                  return {
                    ...d,
                    status: docStatus,
                    selected_file_ids: Object.prototype.hasOwnProperty.call(data, 'selected_file_ids')
                      ? (parsedSelectedFileIds ?? null)
                      : d.selected_file_ids,
                    files_read: Object.prototype.hasOwnProperty.call(data, 'files_read')
                      ? (parsedFilesRead ?? null)
                      : d.files_read,
                    extraction_pending_supplements: hasExtractionPendingSupplements
                      ? parsedExtractionPendingSupplements
                      : d.extraction_pending_supplements,
                    skip_reason: Object.prototype.hasOwnProperty.call(data, 'skip_reason')
                      ? (parsedSkipReason ?? null)
                      : d.skip_reason,
                    result_files: resultFiles,
                    output_status: data.output_status ?? d.output_status,
                    output_branches: branches ?? d.output_branches,
                    error_message: data.error_message ?? d.error_message,
                    processing_time_ms: data.processing_time_ms ?? d.processing_time_ms,
                    trace_id: data.trace_id ?? d.trace_id,
                    adapter_keys: data.adapter_keys ?? d.adapter_keys,
                    extraction_result_ids: data.extraction_result_ids ?? d.extraction_result_ids,
                    extraction_result_refs: data.extraction_result_refs ?? d.extraction_result_refs,
                    flow_run_id: data.flow_run_id ?? d.flow_run_id,
                    origin_session_id: data.origin_session_id ?? d.origin_session_id,
                    review_session_ids: Object.prototype.hasOwnProperty.call(data, 'review_session_ids')
                      ? (Array.isArray(data.review_session_ids) ? data.review_session_ids : [])
                      : d.review_session_ids,
                    set_aside: setAside,
                    curation_handoff_notice: curationHandoffNotice !== undefined
                      ? curationHandoffNotice
                      : d.curation_handoff_notice,
                  };
                }
                return d;
              }),
            }));
            break;
          }

          case 'BATCH_COMPLETE': {
            const status = requireBatchEventEnum(
              data.status,
              BATCH_COMPLETION_STATUSES,
              'status',
              data.type,
            );
            const completedDocs = requireBatchEventNumber(
              data.completed_documents,
              'completed_documents',
              data.type,
            );
            const failedDocs = requireBatchEventNumber(data.failed_documents, 'failed_documents', data.type);
            const skippedDocs = requireBatchEventNumber(data.skipped_documents, 'skipped_documents', data.type);
            const reviewPending = requireBatchEventNumber(data.review_pending_documents, 'review_pending_documents', data.type);
            const reviewExhausted = requireBatchEventNumber(data.review_exhausted_documents, 'review_exhausted_documents', data.type);
            const interrupted = requireBatchEventNumber(data.interrupted_documents, 'interrupted_documents', data.type);
            const partialDocs = requireBatchEventNumber(data.partial_documents, 'partial_documents', data.type);
            const totalDocs = requireBatchEventNumber(data.total_documents, 'total_documents', data.type);
            const provenance = parseDocumentProvenanceMap(
              data.document_provenance,
              data.type,
              DOCUMENT_STATUSES,
            );
            const fullySuccessfulDocs = Math.max(0, completedDocs - partialDocs);
            const skippedSummarySuffix = skippedDocs > 0 ? `, ${skippedDocs} skipped` : '';

            // Add completion audit event
            addAuditEvent({
              type: 'SUPERVISOR_COMPLETE',
              timestamp: new Date(),
              sessionId: batchId,
              details: {
                message: status === 'cancelled'
                  ? 'Batch processing cancelled'
                  : `Batch completed: ${fullySuccessfulDocs} successful, ${partialDocs} partial, ${failedDocs} failed${skippedSummarySuffix}, ${reviewPending} awaiting review, ${reviewExhausted} review limits reached, ${interrupted} interrupted`,
                totalSteps: totalDocs,
              },
            });

            setBatchState(prev => ({
              ...prev,
              status: status === 'cancelled' ? 'cancelled' : 'completed',
              completedCount: completedDocs,
              failedCount: failedDocs,
              skippedCount: skippedDocs,
              reviewPendingCount: reviewPending, reviewExhaustedCount: reviewExhausted, interruptedCount: interrupted,
              documents: applyDocumentProvenance(prev.documents, provenance),
            }));
            stop();
            // Refresh terminal batch pending-supplement metadata so live and
            // historical warnings reflect post-run readiness accurately.
            void refreshBatchPendingSupplements(batchId);
            // Show toast notification
            if (status === 'cancelled') {
              setSnackbar({
                open: true,
                message: 'Batch cancelled. Any work in progress is stopping. Saved results and review history are retained.',
                severity: 'info',
              });
            } else if (reviewPending + reviewExhausted + interrupted > 0) {
              setSnackbar({open: true, severity: 'warning',
                message: `Batch finished: ${reviewPending} awaiting review, ${reviewExhausted} review limits reached, ${interrupted} interrupted${skippedSummarySuffix}. Saved results are retained.`});
            } else if (failedDocs > 0) {
              setSnackbar({
                open: true,
                message: `Batch completed: ${fullySuccessfulDocs} complete, ${partialDocs} partial, ${failedDocs} failed${skippedSummarySuffix}, ${reviewPending} awaiting review, ${reviewExhausted} review limits reached, ${interrupted} interrupted`,
                severity: 'error',
              });
            } else if (partialDocs > 0) {
              setSnackbar({
                open: true,
                message: `Batch completed with partial output: ${fullySuccessfulDocs} complete, ${partialDocs} partial${skippedSummarySuffix}`,
                severity: 'warning',
              });
            } else {
              setSnackbar({
                open: true,
                message: `Batch completed successfully: ${completedDocs} documents processed${skippedSummarySuffix}`,
                severity: 'success',
              });
            }
            break;
          }

          case 'ERROR': {
            const errorMessage = requireBatchEventString(data.message, 'message', data.type);
            // Add error audit event
            addAuditEvent({
              type: 'SUPERVISOR_ERROR',
              timestamp: new Date(),
              sessionId: batchId,
              details: {
                error: errorMessage,
                context: 'Batch processing stream error',
              },
            });
            console.error('Batch stream error:', errorMessage);
            // A server-side stream failure can also end with a transport EOF.
            // Keep observing so the normal reconnect restores the batch snapshot.
            break;
          }

          default:
            if (data.type === 'CURATION_HANDOFF_READY') {
              const handoff = data.details && typeof data.details === 'object' ? data.details : {};
              const handoffDocumentId = data.document_id ?? handoff.document_id;
              const readySessionIds = Array.isArray(handoff.review_session_ids)
                ? handoff.review_session_ids
                : [];
              if (readySessionIds.length > 0) {
                invalidateCurationQueries();
              }
              if (typeof handoffDocumentId === 'string') {
                setCurationHandoffNoticeByDocId((prev) => {
                  if (!prev[handoffDocumentId]) return prev;
                  const next = { ...prev };
                  delete next[handoffDocumentId];
                  return next;
                });
              }
              setBatchState(prev => ({
                ...prev,
                documents: prev.documents.map(d => d.document_id === handoffDocumentId
                  ? {
                      ...d,
                      adapter_keys: Array.isArray(handoff.adapter_keys) ? handoff.adapter_keys : [],
                      origin_session_id: data.origin_session_id ?? data.session_id ?? d.origin_session_id,
                      review_session_ids: readySessionIds,
                      curation_handoff_notice: readySessionIds.length > 0 ? null : d.curation_handoff_notice,
                    }
                  : d),
              }));
            }

            if (data.type === 'CURATION_HANDOFF_NOTICE') {
              const notice = data.details && typeof data.details === 'object' ? data.details : {};
              const noticeDocId = data.document_id ?? notice.document_id;
              const noticeStatus = notice.status === 'skipped' ? 'skipped' : 'failed';
              const noticeReason = typeof notice.reason === 'string' && notice.reason.trim()
                ? notice.reason.trim()
                : 'Could not prepare a Review & Curate session for this paper.';
              if (typeof noticeDocId === 'string') {
                setCurationHandoffNoticeByDocId((prev) => ({
                  ...prev,
                  [noticeDocId]: { status: noticeStatus, reason: noticeReason },
                }));
                const docTitle = batchDocumentsRef.current.find((doc) => doc.document_id === noticeDocId)?.title
                  || noticeDocId;
                addAuditEvent({
                  type: 'DOMAIN_WARNING',
                  timestamp: new Date(),
                  sessionId: batchId,
                  details: {
                    message: noticeStatus === 'skipped'
                      ? `${docTitle}: Skipped for Review & Curate — ${noticeReason}`
                      : `${docTitle}: Could not send to Review & Curate — ${noticeReason}`,
                  },
                }, `batch-document:${noticeDocId}:curation-handoff-notice:${noticeStatus}`);
              }
            }

            // Capture trace_id from RUN_STARTED event and associate with document
            if (data.type === 'RUN_STARTED' && data.trace_id && data.document_id) {
              setBatchState(prev => ({
                ...prev,
                documents: prev.documents.map(d => {
                  if (d.document_id === data.document_id) {
                    return { ...d, trace_id: data.trace_id };
                  }
                  return d;
                }),
              }));
            }

            // Forward only valid audit events from flow execution to the panel
            // Filter out streaming text chunks, progress events, etc.
            if (data.type && data.timestamp && isValidAuditEventType(data.type)) {
              addAuditEvent({
                type: data.type as AuditEventType,
                timestamp: new Date(data.timestamp),
                sessionId: batchId,
                details: data.details || {},
              });
            }
            break;
        }
      } catch (e) {
        console.error('Failed to parse SSE event:', e);
        const message = e instanceof Error ? e.message : String(e);
        addAuditEvent({
          type: 'SUPERVISOR_ERROR',
          timestamp: new Date(),
          sessionId: batchId,
          details: {
            error: message,
            context: 'Batch processing stream handler failed',
          },
        });
        setSnackbar({ open: true, message, severity: 'error' });
      }
      return false;
    });
  }, [activeBatchId, batchState.status, addAuditEvent, invalidateCurationQueries, refreshBatchPendingSupplements]);

  // Auto-resume running batch on mount
  useEffect(() => {
    // Only auto-resume once, and never after an explicit batch selection/start/reset
    if (
      hasAutoResumed
      || suppressAutoResumeRef.current
      || loadingRecentBatches
      || activeBatchId
      || batchState.status !== 'setup'
    ) {
      return;
    }

    // Find any running or pending batch
    const runningBatch = activeSummaries.find(b => b.status === 'running' || b.status === 'pending');
    if (runningBatch) {
      setHasAutoResumed(true);
      invalidatePendingRecentBatchRequest();
      const requestSeq = recentBatchRequestSeqRef.current;
      const controller = new AbortController();
      recentBatchAbortControllerRef.current = controller;
      // Auto-resume this batch
      (async () => {
        try {
          const response = await fetch(`/api/batches/${runningBatch.id}`, {
            credentials: 'include',
            signal: controller.signal,
          });
          if (!isMountedRef.current || requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
            return;
          }
          if (!response.ok) return;
          const batch: BatchResponse = await response.json();
          if (!isMountedRef.current || requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
            return;
          }

          setExpandedReadDocIds({});
          setIsSendingBatchToCuration(false);
          setSendingCurationDocIds(new Set());
          setCurationHandoffNoticeByDocId({});
          setBatchCurationSendSummary(null);
          setDismissedDerivedCurationSummaryKey(null);
          setActiveBatchId(runningBatch.id);
          setBatchState({
            status: batch.status === 'pending' ? 'running' : batch.status,
            documents: batch.documents.map(mapBatchDocument),
            selectedFlowId: batch.flow_id,
            selectedFlowName: batch.flow_name ?? runningBatch.flow_name ?? null,
            flowValidation: null,
            completedCount: batch.completed_documents,
            failedCount: batch.failed_documents,
            skippedCount: batch.skipped_documents ?? 0,
            reviewPendingCount: batch.review_pending_documents,
            reviewExhaustedCount: batch.review_exhausted_documents,
            interruptedCount: batch.interrupted_documents,
            totalCount: batch.total_documents,
          });

          // Load saved audit events from localStorage
          replaceAuditEvents(loadAuditEventsFromStorage(runningBatch.id));
        } catch (error) {
          if (requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
            return;
          }
          console.error('Failed to auto-resume batch:', error);
        } finally {
          if (recentBatchAbortControllerRef.current === controller) {
            recentBatchAbortControllerRef.current = null;
          }
        }
      })();
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSummaries, loadingRecentBatches, hasAutoResumed, activeBatchId, batchState.status]);

  // Derived setup file-loading and runnable counts
  const setupDocuments = batchState.status === 'setup' ? batchState.documents : [];
  const anyFilesLoading = setupDocuments.some((doc) => {
    const fileState = filesByDocId[doc.document_id];
    return !fileState || fileState.status === 'loading';
  });
  const anyFilesError = setupDocuments.some((doc) => filesByDocId[doc.document_id]?.status === 'error');
  const runnableDocumentCount = setupDocuments.filter(
    (doc) => (selectedFileIdsByDocId[doc.document_id] ?? []).length > 0,
  ).length;

  // Start batch processing
  const handleStartBatch = async () => {
    if (
      !batchState.selectedFlowId
      || !batchState.flowValidation?.valid
      || batchState.documents.length === 0
      || anyFilesLoading
      || anyFilesError
      || runnableDocumentCount === 0
      || isStartingBatch
    ) {
      return;
    }

    const documentsPayload = batchState.documents.map((doc) => ({
      document_id: doc.document_id,
      selected_file_ids: selectedFileIdsByDocId[doc.document_id] ?? [],
    }));

    suppressAutoResumeRef.current = true;
    invalidatePendingRecentBatchRequest();
    setIsStartingBatch(true);

    try {
      const response = await fetch('/api/batches', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({
          flow_id: batchState.selectedFlowId,
          documents: documentsPayload,
          ...(sendToCuration && !batchState.flowValidation?.has_curation_handoff
            ? { send_to_curation: true }
            : {}),
        }),
      });

      if (!response.ok) {
        const errorPayload = await response.json().catch(() => null);
        const messages = extractBatchApiErrorMessages(errorPayload, 'Failed to start batch');
        throw new Error(messages.join('; '));
      }

      const batch = parseCreatedBatchResponse(await response.json());
      const mappedDocuments = batch.documents.map(mapBatchDocument);
      const runnableFromServer = Math.max(0, batch.total_documents - batch.skipped_documents);

      setExpandedReadDocIds({});
      setCurationHandoffNoticeByDocId({});
      setBatchCurationSendSummary(null);
      setActiveBatchId(batch.id);
      setBatchState((prev) => ({
        ...prev,
        status: batch.status === 'pending' ? 'running' : batch.status,
        documents: mappedDocuments,
        selectedFlowId: batch.flow_id,
        selectedFlowName: batch.flow_name ?? null,
        completedCount: batch.completed_documents,
        failedCount: batch.failed_documents,
        skippedCount: batch.skipped_documents,
        reviewPendingCount: batch.review_pending_documents,
        reviewExhaustedCount: batch.review_exhausted_documents,
        interruptedCount: batch.interrupted_documents,
        totalCount: batch.total_documents,
      }));

      replaceAuditEvents([]);
      // Add initial audit event for batch start
      addAuditEvent({
        type: 'SUPERVISOR_START',
        timestamp: new Date(),
        sessionId: batch.id,
        details: {
          message: batch.skipped_documents > 0
            ? `Starting batch processing: ${runnableFromServer} of ${batch.total_documents} documents (${batch.skipped_documents} skipped)`
            : `Starting batch processing: ${batch.total_documents} documents`,
        },
      });
    } catch (error) {
      console.error('Failed to start batch:', error);
      // CR-8: Show user-facing error message
      setSnackbar({
        open: true,
        message: error instanceof Error ? error.message : 'Failed to start batch processing',
        severity: 'error',
      });
    } finally {
      setIsStartingBatch(false);
    }
  };

  // Cancel batch
  const handleCancelBatch = async () => {
    if (!activeBatchId) {
      return;
    }

    try {
      const response = await fetch(`/api/batches/${activeBatchId}/cancel`, {
        method: 'POST',
        credentials: 'include',
      });

      if (!response.ok) {
        const error = await response.json();
        console.error('Failed to cancel batch:', error.detail);
        return;
      }

      // SSE will send BATCH_COMPLETE event with cancelled status
    } catch (error) {
      console.error('Failed to cancel batch:', error);
    }
  };

  // Navigate to documents page to select documents
  const handleChangeDocuments = () => {
    navigate('/weaviate/documents');
  };

  const getMissingOutputSummary = (doc: BatchDocument): string => {
    return (doc.output_branches ?? [])
      .filter((branch) => branch.status === 'missing')
      .map((branch) => {
        const label = branch.formatter_label ?? branch.output_node_id;
        return branch.failure_reason
          ? `${label}: ${branch.failure_reason}`
          : `${label}: no output`;
      })
      .join(' · ');
  };

  const getEmptyOutputSummary = (doc: BatchDocument): string => {
    const hasEmptyOutput = doc.output_branches?.some(branch => (
      branch.status === 'completed'
      && branch.output?.type === 'CHAT_OUTPUT_READY'
      && branch.output.extraction_outcome === 'no_results'
      && branch.output.formatter_node_id === branch.output_node_id
    ));
    return hasEmptyOutput
      ? 'An extraction finished with zero objects; no file was created for that result. This does not establish that the source has no relevant findings.'
      : '';
  };

  // Download one formatter branch result.
  const handleDownloadFile = (resultFile: BatchResultFile) => {
    window.open(resultFile.download_url, '_blank');
  };

  // Send explicit paper selection (toolbar selection or single row) to Review & Curate
  const handleSendToReviewAndCurate = useCallback(async (
    request:
      | { scope: 'toolbar'; documentIds: string[] }
      | { scope: 'row'; documentId: string },
  ) => {
    const targetBatchId = activeBatchIdRef.current;
    if (!targetBatchId) {
      return;
    }
    const isRowAction = request.scope === 'row';
    const targetDocumentIds = isRowAction
      ? (request.documentId ? [request.documentId] : [])
      : Array.from(new Set(request.documentIds.filter(Boolean)));
    if (targetDocumentIds.length === 0) {
      return;
    }
    const rowDocId = isRowAction ? targetDocumentIds[0] : null;
    const soleTargetDocId = targetDocumentIds.length === 1 ? targetDocumentIds[0] : null;
    if (isSendingBatchToCuration) {
      return;
    }
    if (rowDocId) {
      if (sendingCurationDocIds.has(rowDocId)) {
        return;
      }
    } else if (sendingCurationDocIds.size > 0) {
      return;
    }

    if (rowDocId) {
      setSendingCurationDocIds((prev) => {
        const next = new Set(prev);
        next.add(rowDocId);
        return next;
      });
    } else {
      setIsSendingBatchToCuration(true);
    }

    try {
      const response = await fetch(`/api/batches/${targetBatchId}/curation-sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ document_ids: targetDocumentIds }),
      });

      if (!response.ok) {
        const { message, code } = await readCurationApiErrorWithCode(response);
        if (!isMountedRef.current || activeBatchIdRef.current !== targetBatchId) {
          return;
        }
        const snackbarMessage =
          response.status === 409 && code === RESULT_QUOTES_REMOVED_FILE_ERROR_CODE
            ? LIBRARY_REMOVE_TEXT.reviewAndCurateAfterRemoval
            : (message || 'Could not send batch results to Review & Curate.');
        if (soleTargetDocId) {
          setCurationHandoffNoticeByDocId((prev) => ({
            ...prev,
            [soleTargetDocId]: { status: 'failed', reason: snackbarMessage },
          }));
          setDismissedDerivedCurationSummaryKey(null);
          setBatchCurationSendSummary(null);
        }
        setSnackbar({
          open: true,
          message: snackbarMessage,
          severity: 'error',
        });
        return;
      }

      const payload = await response.json() as BatchCurationSessionsResponse;
      if (payload.created_count > 0) {
        invalidateCurationQueries();
      }
      if (!isMountedRef.current || activeBatchIdRef.current !== targetBatchId) {
        return;
      }

      const byDocId = new Map(payload.documents.map((item) => [item.document_id, item]));
      setBatchState((prev) => ({
        ...prev,
        documents: prev.documents.map((doc) => {
          const result = byDocId.get(doc.document_id);
          if (!result) {
            return doc;
          }
          if (result.review_session_ids.length > 0) {
            return {
              ...doc,
              review_session_ids: result.review_session_ids,
              adapter_keys: result.adapter_keys.length > 0 ? result.adapter_keys : doc.adapter_keys,
              flow_run_id: payload.flow_run_id || doc.flow_run_id,
              curation_handoff_notice: null,
            };
          }
          if (result.status === 'failed' || result.status === 'skipped') {
            return {
              ...doc,
              curation_handoff_notice: {
                status: result.status,
                reason: result.reason
                  || (result.status === 'skipped'
                    ? 'No extracted records available for Review & Curate'
                    : 'Could not prepare a Review & Curate session for this paper.'),
              },
            };
          }
          return doc;
        }),
      }));

      setCurationHandoffNoticeByDocId((prev) => {
        const next = { ...prev };
        for (const item of payload.documents) {
          if (item.status === 'failed' || item.status === 'skipped') {
            next[item.document_id] = {
              status: item.status,
              reason: item.reason
                || (item.status === 'skipped'
                  ? 'No extracted records available for Review & Curate'
                  : 'Could not prepare a Review & Curate session for this paper.'),
            };
          } else {
            delete next[item.document_id];
          }
        }
        return next;
      });
      setDismissedDerivedCurationSummaryKey(null);
      if (!isRowAction) {
        setBatchCurationSendSummary(buildBatchCurationSendSummaryAlert(payload));
      } else {
        setBatchCurationSendSummary(null);
      }

      const readyCount = payload.created_count + payload.reused_count;
      if (payload.failed_count > 0) {
        const firstFailure = payload.documents.find((item) => item.status === 'failed');
        setSnackbar({
          open: true,
          message: readyCount > 0
            ? `Prepared ${readyCount} ${readyCount === 1 ? 'paper' : 'papers'} for Review & Curate; ${payload.failed_count} could not be sent.`
            : (firstFailure?.reason || 'Could not send papers to Review & Curate.'),
          severity: 'warning',
        });
      } else if (payload.created_count > 0) {
        setSnackbar({
          open: true,
          message: payload.created_count === 1
            ? 'Sent 1 paper to Review & Curate.'
            : `Sent ${payload.created_count} papers to Review & Curate.`,
          severity: 'success',
        });
      } else if (payload.reused_count > 0) {
        setSnackbar({
          open: true,
          message: 'Review & Curate sessions are already ready.',
          severity: 'info',
        });
      } else {
        const firstSkipped = payload.documents.find((item) => item.status === 'skipped');
        setSnackbar({
          open: true,
          message: firstSkipped?.reason || 'No extracted records available for Review & Curate.',
          severity: 'info',
        });
      }
    } catch (error) {
      console.error('Error sending batch to Review & Curate:', error);
      if (isMountedRef.current && activeBatchIdRef.current === targetBatchId) {
        const errorMessage = error instanceof Error
          ? error.message
          : 'Failed to send results to Review & Curate';
        if (soleTargetDocId) {
          setCurationHandoffNoticeByDocId((prev) => ({
            ...prev,
            [soleTargetDocId]: { status: 'failed', reason: errorMessage },
          }));
          setDismissedDerivedCurationSummaryKey(null);
          setBatchCurationSendSummary(null);
        }
        setSnackbar({
          open: true,
          message: errorMessage,
          severity: 'error',
        });
      }
    } finally {
      if (isMountedRef.current && activeBatchIdRef.current === targetBatchId) {
        if (rowDocId) {
          setSendingCurationDocIds((prev) => {
            if (!prev.has(rowDocId)) return prev;
            const next = new Set(prev);
            next.delete(rowDocId);
            return next;
          });
        } else {
          setIsSendingBatchToCuration(false);
        }
      }
    }
  }, [invalidateCurationQueries, isSendingBatchToCuration, sendingCurationDocIds]);

  // Download all results as ZIP
  const handleDownloadZip = async () => {
    if (!activeBatchId) {
      console.error('No active batch ID for ZIP download');
      return;
    }
    try {
      const response = await fetch(`/api/batches/${activeBatchId}/download-zip`, {
        credentials: 'include',
      });
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || 'Failed to download ZIP');
      }
      // Get the blob and trigger download
      const blob = await response.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `batch_${activeBatchId}_results.zip`;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);
    } catch (error) {
      console.error('Error downloading ZIP:', error);
      setSnackbar({
        open: true,
        message: error instanceof Error ? error.message : 'Failed to download ZIP',
        severity: 'error',
      });
    }
  };

  // Document actions menu handlers
  const handleDocumentMenuOpen = (event: React.MouseEvent<HTMLElement>, doc: BatchDocument) => {
    setMenuAnchorEl(event.currentTarget);
    setMenuDocument(doc);
  };

  const handleDocumentMenuClose = () => {
    setMenuAnchorEl(null);
    setMenuDocument(null);
  };

  const handleCopyTraceId = () => {
    if (!menuDocument?.trace_id) {
      setSnackbar({
        open: true,
        message: 'No trace available yet. Document must be processing or completed.',
        severity: 'error',
      });
      handleDocumentMenuClose();
      return;
    }
    navigator.clipboard.writeText(menuDocument.trace_id).then(() => {
      setSnackbar({
        open: true,
        message: `Trace ID copied: ${menuDocument.trace_id!.slice(0, 12)}...`,
        severity: 'info',
      });
    }).catch(err => {
      console.error('Failed to copy trace ID:', err);
    });
    handleDocumentMenuClose();
  };

  const handleProvideFeedback = () => {
    if (!menuDocument?.trace_id) {
      setSnackbar({
        open: true,
        message: 'No trace available yet. Document must be processing or completed.',
        severity: 'error',
      });
      handleDocumentMenuClose();
      return;
    }
    setFeedbackDocument(menuDocument);
    setFeedbackDialogOpen(true);
    handleDocumentMenuClose();
  };

  const handleFeedbackDialogClose = () => {
    setFeedbackDialogOpen(false);
    setFeedbackDocument(null);
  };

  const handleFeedbackSubmit = async (feedback: {
    session_id: string;
    curator_id: string;
    feedback_text: string;
    trace_ids: string[];
  }) => {
    try {
      await submitFeedback(feedback);
    } catch (error) {
      setSnackbar({
        open: true,
        message: 'Failed to submit feedback. Please try again.',
        severity: 'error',
      });
      throw error; // Re-throw so FeedbackDialog can handle it
    }
  };

  // View a recent batch (load its details)
  const handleViewRecentBatch = async (batchId: string) => {
    if (isStartingBatch) {
      return;
    }
    suppressAutoResumeRef.current = true;
    setHasAutoResumed(true);
    invalidatePendingRecentBatchRequest();
    const requestSeq = recentBatchRequestSeqRef.current;
    const controller = new AbortController();
    recentBatchAbortControllerRef.current = controller;

    try {
      const response = await fetch(`/api/batches/${batchId}`, {
        credentials: 'include',
        signal: controller.signal,
      });
      if (requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
        return;
      }
      if (!response.ok) {
        throw new Error('Failed to load batch');
      }
      const batch: BatchResponse = await response.json();
      if (requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
        return;
      }

      setExpandedReadDocIds({});
      setIsSendingBatchToCuration(false);
      setSendingCurationDocIds(new Set());
      setCurationHandoffNoticeByDocId({});
      setBatchCurationSendSummary(null);
      setDismissedDerivedCurationSummaryKey(null);
      // Set the active batch ID for downloads
      setActiveBatchId(batchId);

      // Update batch state with the loaded batch
      setBatchState({
        status: batch.status === 'pending' ? 'running' : batch.status,
        documents: batch.documents.map(mapBatchDocument),
        selectedFlowId: batch.flow_id,
        selectedFlowName: batch.flow_name ?? recentBatches.find((b) => b.id === batchId)?.flow_name ?? null,
        flowValidation: null,
        completedCount: batch.completed_documents,
        failedCount: batch.failed_documents,
        skippedCount: batch.skipped_documents ?? 0,
        reviewPendingCount: batch.review_pending_documents,
        reviewExhaustedCount: batch.review_exhausted_documents,
        interruptedCount: batch.interrupted_documents,
        totalCount: batch.total_documents,
      });

      // Load saved audit events from localStorage
      replaceAuditEvents(loadAuditEventsFromStorage(batchId));
    } catch (error) {
      if (requestSeq !== recentBatchRequestSeqRef.current || controller.signal.aborted) {
        return;
      }
      console.error('Error loading batch:', error);
      setSnackbar({
        open: true,
        message: 'Failed to load batch details',
        severity: 'error',
      });
    } finally {
      if (recentBatchAbortControllerRef.current === controller) {
        recentBatchAbortControllerRef.current = null;
      }
    }
  };

  const reviewOutcomeLabel = (status: DocumentStatus): string | undefined => ({
    review_pending: 'Awaiting review — saved results retained',
    review_exhausted: 'Review limit reached — saved results retained',
    interrupted: 'Interrupted — saved results retained',
  } as Partial<Record<DocumentStatus, string>>)[status];
  const reviewedStopCount = batchState.reviewPendingCount + batchState.reviewExhaustedCount + batchState.interruptedCount;

  const resolvedFlowName =
    flows.find((f) => f.id === batchState.selectedFlowId)?.name
    || batchState.selectedFlowName
    || null;

  // Papers that finished with records the review set aside
  const setAsideDocuments = batchState.documents.filter(
    (doc): doc is BatchDocument & { set_aside: FlowSetAsideSummary } => doc.status === 'completed' && doc.set_aside !== null,
  );
  const setAsideTotal = setAsideDocuments.reduce((sum, doc) => sum + doc.set_aside.count, 0);
  const setAsidePlacements = setAsideDocuments.map((doc) => setAsidePlacement(doc.set_aside));
  const setAsideAnyLeftOut = setAsidePlacements.some(isLeftOutSomewhere);
  const setAsideAllLeftOut = setAsidePlacements.length > 0 && setAsidePlacements.every((placement) => placement === 'left_out');
  const setAsideAllIncluded = setAsidePlacements.length > 0 && setAsidePlacements.every((placement) => placement === 'included');
  const setAsideChipLabel = setAsideAllIncluded
    ? `${recordCountText(setAsideTotal)} set aside, in the file`
    : `${recordCountText(setAsideTotal)} set aside`;
  const setAsideSummarySentence = setAsideAllLeftOut
    ? 'They are not in the files.'
    : setAsideAnyLeftOut
      ? 'Some are not in the files.'
      : setAsideAllIncluded
        ? 'They are in the files, marked "set aside".'
        : '';
  const setAsidePapers: SetAsidePaper[] = activeBatchId
    ? setAsideViewer.documents.flatMap((doc) => (doc.set_aside
      ? [{
        documentId: doc.document_id,
        flowRunId: activeBatchId,
        title: doc.title,
        count: doc.set_aside.count,
        placement: setAsidePlacement(doc.set_aside),
      }]
      : []))
    : [];

  const handleStartNewBatch = useCallback(() => {
    suppressAutoResumeRef.current = true;
    invalidatePendingRecentBatchRequest();
    setActiveBatchId(null);
    setSendToCuration(false);
    setIsSendingBatchToCuration(false);
    setSendingCurationDocIds(new Set());
    setCurationHandoffNoticeByDocId({});
    setBatchCurationSendSummary(null);
    setDismissedDerivedCurationSummaryKey(null);
    setExpandedReadDocIds({});
    setFilesByDocId({});
    setSelectedFileIdsByDocId({});
    setClearedBySupplementsOnlyDocIds(new Set());
    setActiveReadingShortcut('all');
    replaceAuditEvents([]);
    setBatchState((prev) => ({
      ...prev,
      status: 'setup',
      documents: [],
      selectedFlowId: null,
      selectedFlowName: null,
      flowValidation: null,
      completedCount: 0,
      failedCount: 0,
      skippedCount: 0,
      reviewPendingCount: 0,
      reviewExhaustedCount: 0,
      interruptedCount: 0,
      totalCount: 0,
    }));
  }, [invalidatePendingRecentBatchRequest, replaceAuditEvents]);

  const renderSetAsideRowNotice = (doc: BatchDocument, summary: FlowSetAsideSummary) => {
    const leftOut = isLeftOutSomewhere(setAsidePlacement(summary));
    const isDark = theme.palette.mode === 'dark';
    return (
      <Box sx={{ mt: 0.75, display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 1 }}>
        <Box
          sx={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 0.5,
            color: leftOut
              ? (isDark ? theme.palette.warning.light : theme.palette.warning.dark)
              : 'text.secondary',
          }}
        >
          <InfoOutlinedIcon aria-hidden sx={{ fontSize: 16, flexShrink: 0 }} />
          <Typography variant="caption" sx={{ fontWeight: leftOut ? 600 : 400, lineHeight: 1.35 }}>
            {setAsideFinishedLabel(summary)}
          </Typography>
        </Box>
        <Button
          type="button"
          size="small"
          variant={leftOut ? 'outlined' : 'text'}
          color={leftOut ? 'warning' : 'primary'}
          aria-label={`${summary.count === 1 ? 'View set-aside record' : 'View set-aside records'} for ${doc.title}`}
          onClick={() => openSetAsideViewer([doc])}
          sx={{
            minHeight: 24,
            py: 0,
            px: leftOut ? 1 : 0.5,
            fontSize: '0.75rem',
            whiteSpace: 'nowrap',
          }}
        >
          {setAsideViewButtonLabel(summary)}
        </Button>
      </Box>
    );
  };

  const renderFilesReadRowSection = (doc: BatchDocument) => {
    if (!canShowFilesReadProvenance(doc.status) || !Array.isArray(doc.files_read) || doc.files_read.length === 0) {
      return null;
    }
    const isExpanded = Boolean(expandedReadDocIds[doc.id]);
    const summaryLabel = formatFilesReadSummary(doc.files_read);
    return (
      <Box>
        <Button
          type="button"
          size="small"
          variant="text"
          color="inherit"
          aria-expanded={isExpanded}
          onClick={() => toggleExpandedFilesRead(doc.id)}
          endIcon={isExpanded ? <ExpandLessIcon sx={{ fontSize: 16 }} /> : <ExpandMoreIcon sx={{ fontSize: 16 }} />}
          sx={{
            p: 0,
            minWidth: 0,
            minHeight: 24,
            fontSize: '0.75rem',
            fontWeight: 500,
            color: 'text.secondary',
            justifyContent: 'flex-start',
            textAlign: 'left',
            '& .MuiButton-endIcon': { ml: 0.25 },
            '&:hover': {
              color: 'text.primary',
              backgroundColor: 'transparent',
            },
          }}
        >
          {summaryLabel}
        </Button>
        {isExpanded && (
          <Box
            component="ul"
            sx={{
              m: 0,
              mt: 0.5,
              pl: 2,
              listStyleType: 'disc',
            }}
          >
            {doc.files_read.map((file) => (
              <Typography
                key={file.file_id}
                component="li"
                variant="caption"
                color="text.secondary"
                sx={{ overflowWrap: 'anywhere', wordBreak: 'break-word', lineHeight: 1.4 }}
              >
                {formatFileReadItemLabel(file)}
              </Typography>
            ))}
          </Box>
        )}
      </Box>
    );
  };

  // Calculate progress percentage
  const processedCount = batchState.completedCount + batchState.failedCount + batchState.skippedCount + reviewedStopCount;
  const progressPercent = batchState.totalCount > 0
    ? (processedCount / batchState.totalCount) * 100
    : 0;

  const isSetup = batchState.status === 'setup';
  const isRunning = batchState.status === 'running';
  const isTerminal = batchState.status === 'completed' || batchState.status === 'cancelled';
  const hasDownloadableFiles = batchState.documents.some(
    (doc) => doc.status === 'completed' && doc.result_files.length > 0,
  );
  const preparedSessionCount = batchState.documents.reduce(
    (sum, doc) => sum + doc.review_session_ids.length,
    0,
  );
  const hasPreparedSessions = preparedSessionCount > 0;
  const sendableDocumentIds = Array.from(
    new Set(
      batchState.documents
        .filter(hasSendableExtractedRecords)
        .map((doc) => doc.document_id)
        .filter(Boolean),
    ),
  );
  const sendableCount = sendableDocumentIds.length;
  const isToolbarSendToCurationDisabled = isSendingBatchToCuration || sendingCurationDocIds.size > 0;
  const flowCapabilitySummary = batchState.flowValidation?.valid
    ? formatFlowCapabilities(batchState.flowValidation)
    : null;
  const flowIncludesCurationHandoff = Boolean(batchState.flowValidation?.has_curation_handoff);
  const shortcutsDisabled = batchState.documents.length === 0 || anyFilesLoading || anyFilesError || isStartingBatch;
  const startDisabled =
    !batchState.selectedFlowId
    || !batchState.flowValidation?.valid
    || batchState.documents.length === 0
    || anyFilesLoading
    || anyFilesError
    || runnableDocumentCount === 0
    || isStartingBatch;

  const getHeaderStatusPill = (): { tone: StatusPillTone; label: string; pulse?: boolean } => {
    if (isSetup) {
      if (batchState.documents.length === 0) {
        return { tone: 'neutral', label: 'No papers selected' };
      }
      const paperNoun = batchState.documents.length === 1 ? 'paper' : 'papers';
      if (anyFilesError) {
        return { tone: 'error', label: 'File error' };
      }
      if (!anyFilesLoading && runnableDocumentCount === 0) {
        return { tone: 'warning', label: 'All skipped' };
      }
      if (startDisabled) {
        const flowInvalid = Boolean(batchState.flowValidation && !batchState.flowValidation.valid);
        return {
          tone: flowInvalid ? 'error' : 'neutral',
          label: `Setup · ${batchState.documents.length} ${paperNoun}`,
        };
      }
      return {
        tone: 'primary',
        label: `Ready to run · ${batchState.documents.length} ${paperNoun}`,
      };
    }
    if (isRunning) {
      return {
        tone: 'primary',
        label: `Running · ${processedCount} / ${batchState.totalCount} done`,
        pulse: true,
      };
    }
    if (batchState.status === 'cancelled') {
      return { tone: 'warning', label: 'Cancelled' };
    }
    const tone: StatusPillTone = batchState.failedCount > 0 && batchState.completedCount === 0
      ? 'error'
      : batchState.failedCount > 0 || reviewedStopCount > 0
        ? 'warning'
        : 'success';
    return {
      tone,
      label: `Completed · ${batchState.completedCount} / ${batchState.totalCount} succeeded`,
    };
  };

  const getRecentBatchPillProps = (status: BatchSummary['status']): { tone: StatusPillTone; label: string } => {
    switch (status) {
      case 'completed':
        return { tone: 'success', label: 'Completed' };
      case 'running':
        return { tone: 'primary', label: 'Running' };
      case 'pending':
        return { tone: 'primary', label: 'Pending' };
      case 'cancelled':
        return { tone: 'warning', label: 'Cancelled' };
      default:
        return { tone: 'neutral', label: status };
    }
  };

  const getDocumentStatusPill = (
    doc: BatchDocument,
    setupMeta?: { isFileLoading: boolean; fileError: string | null; skipWarning: string | null },
  ): { tone: StatusPillTone; label: string; pulse?: boolean } => {
    if (isSetup && setupMeta) {
      if (setupMeta.isFileLoading) return { tone: 'neutral', label: 'Loading' };
      if (setupMeta.fileError) return { tone: 'error', label: 'File error' };
      if (setupMeta.skipWarning) return { tone: 'warning', label: 'Will skip' };
      return { tone: 'neutral', label: 'Queued' };
    }

    switch (doc.status) {
      case 'processing':
        return { tone: 'primary', label: 'Running', pulse: true };
      case 'completed':
        return doc.output_status === 'partial'
          ? { tone: 'warning', label: 'Partial' }
          : { tone: 'success', label: 'Complete' };
      case 'failed':
        return { tone: 'error', label: 'Failed' };
      case 'skipped':
        return { tone: 'neutral', label: 'Skipped' };
      case 'review_pending':
        return { tone: 'warning', label: 'Awaiting review' };
      case 'review_exhausted':
        return { tone: 'warning', label: 'Review limit' };
      case 'interrupted':
        return { tone: 'warning', label: 'Interrupted' };
      default:
        return { tone: 'neutral', label: 'Queued' };
    }
  };

  const headerPill = getHeaderStatusPill();
  const isFlowInvalid = isSetup && Boolean(batchState.flowValidation && !batchState.flowValidation.valid);
  const isFlowValid = isSetup && Boolean(batchState.flowValidation?.valid);

  const setupPendingDocIdsKey = batchState.status === 'setup'
    ? batchState.documents
        .filter(
          (doc) =>
            (filesByDocId[doc.document_id]?.pendingSupplements.length ?? 0) > 0
            || unconfirmedRefreshDocIds.has(doc.document_id),
        )
        .map((doc) => doc.document_id)
        .join('\0')
    : '';

  useEffect(() => {
    if (batchState.status !== 'setup' || !setupDocIdsKey) {
      return;
    }
    const setupDocIdSet = new Set(setupDocIdsKey.split('\0'));
    return onPaperFilesRefresh((signal) => {
      if (setupDocIdSet.has(signal.documentId)) {
        void loadDocumentFiles(signal.documentId, { background: true, fromRefreshSignal: true });
      }
    });
  }, [batchState.status, loadDocumentFiles, setupDocIdsKey]);

  useEffect(() => {
    if (batchState.status !== 'setup' || !setupPendingDocIdsKey) {
      return;
    }
    const pendingDocIds = setupPendingDocIdsKey.split('\0');
    const timer = window.setInterval(() => {
      for (const docId of pendingDocIds) {
        void loadDocumentFiles(docId, { background: true });
      }
    }, PAPER_FILES_PENDING_POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [batchState.status, loadDocumentFiles, setupPendingDocIdsKey]);

  const runDocIdsKey = batchState.status !== 'setup' && activeBatchId
    ? batchState.documents.map((doc) => doc.document_id).join('\0')
    : '';
  const runPendingDocIdsKey = batchState.status !== 'setup' && activeBatchId
    ? batchState.documents
        .filter((doc) => (doc.pending_supplements?.length ?? 0) > 0)
        .map((doc) => doc.document_id)
        .join('\0')
    : '';

  useEffect(() => {
    if (batchState.status === 'setup' || !activeBatchId || !runDocIdsKey) {
      setUnconfirmedRunRefreshBatchId(null);
      return;
    }
    const runDocIdSet = new Set(runDocIdsKey.split('\0'));
    return onPaperFilesRefresh((signal) => {
      if (runDocIdSet.has(signal.documentId)) {
        void refreshBatchPendingSupplements(activeBatchId, { fromRefreshSignal: true });
      }
    });
  }, [activeBatchId, batchState.status, refreshBatchPendingSupplements, runDocIdsKey]);

  const hasUnconfirmedRunRefresh = Boolean(
    activeBatchId && unconfirmedRunRefreshBatchId === activeBatchId,
  );

  useEffect(() => {
    if (batchState.status === 'setup' || !activeBatchId || (!runPendingDocIdsKey && !hasUnconfirmedRunRefresh)) {
      return;
    }
    const timer = window.setInterval(() => {
      void refreshBatchPendingSupplements(activeBatchId);
    }, PAPER_FILES_PENDING_POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [activeBatchId, batchState.status, hasUnconfirmedRunRefresh, refreshBatchPendingSupplements, runPendingDocIdsKey]);

  const setupPendingPapersCount = isSetup
    ? batchState.documents.filter(
        (doc) => (filesByDocId[doc.document_id]?.pendingSupplements.length ?? 0) > 0,
      ).length
    : 0;

  const derivedCurationSendSummary = !isSetup
    ? buildCurationHandoffSummaryFromDocuments(batchState.documents, curationHandoffNoticeByDocId)
    : null;
  const derivedCurationSummaryKey = derivedCurationSendSummary
    ? `${activeBatchId ?? ''}:${derivedCurationSendSummary.severity}:${derivedCurationSendSummary.message}`
    : null;
  const activeCurationSendSummary = batchCurationSendSummary
    ?? (derivedCurationSummaryKey && derivedCurationSummaryKey !== dismissedDerivedCurationSummaryKey
      ? derivedCurationSendSummary
      : null);

  const hasActiveNotices = Boolean(
    (isSetup && (flowLoadError || isFlowInvalid || anyFilesError || setupPendingPapersCount > 0))
    || (!isSetup && activeCurationSendSummary !== null)
    || (isTerminal && setAsideDocuments.length > 1),
  );

  const readingScopeOptions: Array<{ key: BatchReadingShortcut; label: string }> = [
    { key: 'all', label: 'All files' },
    { key: 'main_only', label: 'Main only' },
    { key: 'supplements_only', label: 'Supplements' },
  ];

  const renderDocumentOutputCell = (
    doc: BatchDocument,
    setupMeta?: { isFileLoading: boolean; fileError: string | null; skipWarning: string | null },
  ) => {
    if (isSetup && setupMeta) {
      if (setupMeta.isFileLoading) {
        return (
          <Typography variant="caption" color="text.secondary">
            Checking files…
          </Typography>
        );
      }
      if (setupMeta.fileError) {
        return (
          <Typography variant="caption" color="error">
            Needs file retry
          </Typography>
        );
      }
      if (setupMeta.skipWarning) {
        return (
          <Typography variant="caption" color="text.secondary">
            Skipped on run
          </Typography>
        );
      }
      return (
        <Typography variant="caption" color="text.secondary">
          Ready
        </Typography>
      );
    }

    if (doc.status === 'skipped') {
      return (
        <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
          {doc.skip_reason?.trim() || DEFAULT_BATCH_SKIP_REASON}
        </Typography>
      );
    }

    if (doc.status === 'processing') {
      return (
        <Box sx={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>
          <CircularProgress size={14} thickness={5} />
          <Typography variant="body2" color="primary" sx={{ fontSize: '0.8125rem', fontWeight: 500 }}>
            Processing...
          </Typography>
        </Box>
      );
    }

    if (doc.status === 'pending') {
      return (
        <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
          Waiting in queue
        </Typography>
      );
    }

    if (doc.status === 'failed') {
      return (
        <Typography
          variant="body2"
          sx={{
            fontSize: '0.8125rem',
            color: theme.palette.mode === 'dark' ? theme.palette.error.light : theme.palette.error.dark,
            overflowWrap: 'anywhere',
          }}
        >
          {doc.error_message || 'Processing failed'}
        </Typography>
      );
    }

    const retainedOutcome = reviewOutcomeLabel(doc.status);
    if (retainedOutcome) {
      return (
        <Typography
          variant="body2"
          sx={{
            fontSize: '0.8125rem',
            color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark,
          }}
        >
          {retainedOutcome}
        </Typography>
      );
    }

    const missingSummary = getMissingOutputSummary(doc);
    const emptySummary = getEmptyOutputSummary(doc);
    const filesSummary = doc.result_files.length > 0
      ? `${doc.output_status === 'partial' ? 'Partial output · ' : ''}${doc.result_files
        .map((resultFile) => `${resultFile.filename}${resultFile.formatter_label ? ` (${resultFile.formatter_label}${resultFile.source_label ? ` from ${resultFile.source_label}` : ''})` : ''}`)
        .join(' · ')}${missingSummary ? ` · Missing: ${missingSummary}` : ''}${emptySummary ? ` · ${emptySummary}` : ''}`
      : emptySummary || (missingSummary ? `Missing: ${missingSummary}` : '');

    return (
      <Box>
        {filesSummary ? (
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap' }}>
            <Typography
              variant="body2"
              color={doc.result_files.length > 0 ? 'text.primary' : 'text.secondary'}
              sx={{ fontSize: '0.8125rem', overflowWrap: 'anywhere' }}
            >
              {filesSummary}
            </Typography>
            {doc.result_files.map((resultFile) => (
              <Tooltip
                key={resultFile.file_id}
                title={`Download ${resultFile.filename}${resultFile.formatter_label ? ` (${resultFile.formatter_label}${resultFile.source_label ? ` from ${resultFile.source_label}` : ''})` : ''}`}
              >
                <IconButton
                  size="small"
                  aria-label={`Download ${resultFile.filename}`}
                  onClick={() => handleDownloadFile(resultFile)}
                  sx={{
                    ...getTactileIconButtonSx(theme),
                    width: 26,
                    height: 26,
                    minHeight: 26,
                  }}
                >
                  <DownloadIcon sx={{ fontSize: 16 }} />
                </IconButton>
              </Tooltip>
            ))}
          </Box>
        ) : doc.review_session_ids.length > 0 ? (
          <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
            {doc.review_session_ids.length === 1
              ? '1 review session ready'
              : `${doc.review_session_ids.length} review sessions ready`}
          </Typography>
        ) : (
          <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
            Finished
          </Typography>
        )}
        {doc.set_aside && renderSetAsideRowNotice(doc, doc.set_aside)}
        {doc.review_session_ids.length === 0 && (curationHandoffNoticeByDocId[doc.document_id] ?? doc.curation_handoff_notice) && (() => {
          const docHandoffNotice = curationHandoffNoticeByDocId[doc.document_id] ?? doc.curation_handoff_notice!;
          return (
            <Typography
              variant="caption"
              data-testid={`batch-doc-curation-notice-${doc.document_id}`}
              sx={{
                display: 'block',
                mt: 0.5,
                color: docHandoffNotice.status === 'failed'
                  ? (theme.palette.mode === 'dark' ? theme.palette.error.light : theme.palette.error.dark)
                  : 'text.secondary',
                overflowWrap: 'anywhere',
              }}
            >
              {docHandoffNotice.status === 'failed'
                ? `Could not send to Review & Curate: ${docHandoffNotice.reason}`
                : `Skipped for Review & Curate: ${docHandoffNotice.reason}`}
            </Typography>
          );
        })()}
      </Box>
    );
  };

  const renderReadingCell = (
    doc: BatchDocument,
    setupMeta?: {
      isFileLoading: boolean;
      fileError: string | null;
      readyFiles: ViewerFile[];
      pendingSupplements: PendingSupplement[];
      selectedIds: string[];
      skipWarning: string | null;
    },
  ) => {
    if (isSetup && setupMeta) {
      return (
        <Box>
          {setupMeta.isFileLoading ? (
            <Typography variant="caption" color="text.secondary">
              Loading files…
            </Typography>
          ) : setupMeta.fileError ? (
            <Box
              role="alert"
              sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap' }}
            >
              <Typography variant="caption" color="error">
                {setupMeta.fileError}
              </Typography>
              <Button
                type="button"
                size="small"
                variant="text"
                disabled={isStartingBatch}
                onClick={() => void loadDocumentFiles(doc.document_id)}
                sx={{ minWidth: 0, minHeight: 24, py: 0, px: 0.5, fontSize: '0.75rem' }}
              >
                Retry
              </Button>
            </Box>
          ) : (
            <FileReadingMenu
              files={setupMeta.readyFiles}
              pendingSupplements={setupMeta.pendingSupplements}
              selectedFileIds={setupMeta.selectedIds}
              onChange={(nextIds) => handleDocumentReadingChange(doc.document_id, nextIds)}
              disabled={isStartingBatch}
              ariaLabel="Reading"
              size="small"
            />
          )}
          {setupMeta.pendingSupplements.length > 0 && (
            <Typography
              variant="caption"
              data-testid={`batch-setup-pending-warning-${doc.document_id}`}
              sx={{
                display: 'block',
                mt: 0.5,
                color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark,
              }}
            >
              {formatBatchSetupPendingSupplementsWarning(setupMeta.pendingSupplements)}
            </Typography>
          )}
          {setupMeta.skipWarning && (
            <Typography
              variant="caption"
              sx={{
                display: 'block',
                mt: 0.5,
                color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark,
              }}
            >
              {setupMeta.skipWarning}
            </Typography>
          )}
        </Box>
      );
    }

    const livePending = doc.pending_supplements ?? [];
    const extractionPending = doc.extraction_pending_supplements ?? [];
    const runPendingNote = formatBatchRunCombinedPendingSupplementsNote(
      livePending,
      extractionPending,
    );

    const provenanceSection = renderFilesReadRowSection(doc);
    const primaryReadNode = provenanceSection ?? (
      doc.status === 'skipped'
        ? (
          <Typography variant="caption" color="text.secondary">
            0 files
          </Typography>
        )
        : Array.isArray(doc.selected_file_ids)
          ? (
            <Typography variant="caption" color="text.secondary">
              {doc.selected_file_ids.length === 0
                ? '0 files'
                : `${doc.selected_file_ids.length} ${doc.selected_file_ids.length === 1 ? 'file' : 'files'} selected`}
            </Typography>
          )
          : (
            <Typography variant="caption" color="text.secondary">
              —
            </Typography>
          )
    );

    if (!runPendingNote) {
      return primaryReadNode;
    }

    return (
      <Box>
        {primaryReadNode}
        <Typography
          variant="caption"
          data-testid={`batch-run-pending-warning-${doc.document_id}`}
          sx={{
            display: 'block',
            mt: 0.5,
            color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark,
          }}
        >
          {runPendingNote}
        </Typography>
      </Box>
    );
  };

  return (
    <Box
      sx={{
        display: 'flex',
        flexDirection: 'column',
        width: '100%',
        height: '100%',
        minHeight: 0,
        overflow: 'hidden',
        bgcolor: 'background.default',
      }}
    >
      {/* Row 1: Compact 54px Top Header Bar */}
      <Box
        component="header"
        sx={{
          minHeight: 54,
          px: 2,
          py: 1,
          borderBottom: 1,
          borderColor: 'divider',
          bgcolor: 'background.paper',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1.5,
          flexWrap: 'wrap',
          flexShrink: 0,
        }}
      >
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, minWidth: 0 }}>
          <Typography
            variant="h6"
            component="h1"
            sx={{ fontWeight: 700, fontSize: '1.0625rem', lineHeight: 1.2, letterSpacing: '-0.01em' }}
          >
            Batch
          </Typography>
          <StatusPill
            tone={headerPill.tone}
            label={headerPill.label}
            pulse={headerPill.pulse}
            data-testid="batch-status-pill"
          />
        </Box>

        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
          {/* Compact Flow Selector + Validation Indicator */}
          <Box sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.75 }}>
            <FormControl
              size="small"
              error={isFlowInvalid}
              sx={{ minWidth: 196, maxWidth: 260 }}
            >
              <Select
                value={batchState.selectedFlowId || ''}
                displayEmpty
                onChange={(e) => handleFlowChange(e.target.value)}
                disabled={!isSetup || loadingFlows || batchState.documents.length === 0 || isStartingBatch}
                inputProps={{ 'aria-label': 'Curation flow' }}
                renderValue={(selected) => {
                  if (!selected) {
                    return (
                      <Typography component="span" variant="body2" color="text.secondary" noWrap sx={{ fontSize: '0.8125rem' }}>
                        {loadingFlows ? 'Loading flows…' : 'Select a flow'}
                      </Typography>
                    );
                  }
                  const displayName =
                    flows.find((f) => f.id === selected)?.name
                    || batchState.selectedFlowName
                    || 'Unknown flow';
                  return (
                    <Typography component="span" variant="body2" noWrap sx={{ fontSize: '0.8125rem', fontWeight: 500 }}>
                      {displayName}
                    </Typography>
                  );
                }}
                sx={{
                  height: 30,
                  borderRadius: '6px',
                  fontSize: '0.8125rem',
                  '& .MuiSelect-select': {
                    py: 0,
                    display: 'flex',
                    alignItems: 'center',
                    height: '30px',
                    boxSizing: 'border-box',
                  },
                }}
              >
                {batchState.selectedFlowId && !flows.some((flow) => flow.id === batchState.selectedFlowId) && (
                  <MenuItem value={batchState.selectedFlowId}>
                    {batchState.selectedFlowName || 'Unknown flow'}
                  </MenuItem>
                )}
                {flows.map((flow) => (
                  <MenuItem key={flow.id} value={flow.id}>
                    {flow.name}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>

            {isFlowValid && flowCapabilitySummary && (
              <Tooltip title={flowCapabilitySummary} arrow>
                <ValidFlowIcon
                  aria-label={flowCapabilitySummary}
                  sx={{ fontSize: 18, color: 'success.main', flexShrink: 0 }}
                />
              </Tooltip>
            )}
            {isFlowInvalid && (
              <Tooltip title={batchState.flowValidation?.errors.join(' · ') || 'Invalid flow'} arrow>
                <InvalidFlowIcon
                  aria-label="Flow validation warning"
                  sx={{ fontSize: 18, color: 'error.main', flexShrink: 0 }}
                />
              </Tooltip>
            )}
          </Box>

          {/* Collapsible Audit Log Drawer Toggle */}
          <Button
            type="button"
            variant="outlined"
            size="small"
            aria-expanded={auditDrawerOpen}
            aria-controls="batch-audit-drawer"
            onClick={() => setAuditDrawerOpen((prev) => !prev)}
            startIcon={<AuditLogIcon sx={{ fontSize: 16 }} />}
            sx={(t) => ({
              ...getTactileButtonSx(t),
              ...(auditDrawerOpen
                ? {
                    borderColor: alpha(t.palette.primary.main, 0.5),
                    backgroundColor: alpha(t.palette.primary.main, t.palette.mode === 'dark' ? 0.16 : 0.08),
                    color: t.palette.mode === 'dark' ? t.palette.primary.light : t.palette.primary.dark,
                  }
                : {}),
            })}
          >
            <span>Audit Log</span>
            <Box
              component="span"
              data-testid="audit-log-count"
              sx={{
                ml: 0.75,
                px: 0.625,
                minWidth: 18,
                height: 18,
                borderRadius: '999px',
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontFamily: MONO_FONT_FAMILY,
                fontSize: '0.6875rem',
                fontWeight: 600,
                lineHeight: 1,
                backgroundColor: isRunning || auditEvents.length > 0
                  ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.24 : 0.14)
                  : alpha(theme.palette.text.primary, theme.palette.mode === 'dark' ? 0.1 : 0.07),
                color: isRunning || auditEvents.length > 0
                  ? (theme.palette.mode === 'dark' ? theme.palette.primary.light : theme.palette.primary.dark)
                  : theme.palette.text.secondary,
              }}
            >
              {auditEvents.length}
            </Box>
          </Button>

          {/* Header Action Hierarchy: 1 Primary CTA (+ 1 quiet secondary on Completed) */}
          {isSetup && (
            <Button
              type="button"
              variant="contained"
              size="small"
              startIcon={<StartIcon sx={{ fontSize: 18 }} />}
              onClick={handleStartBatch}
              disabled={startDisabled}
            >
              Run batch
            </Button>
          )}

          {isRunning && (
            <>
              {sendableCount > 0 && activeBatchId && (
                <Button
                  type="button"
                  variant="outlined"
                  size="small"
                  disabled={isToolbarSendToCurationDisabled}
                  startIcon={
                    isSendingBatchToCuration
                      ? <CircularProgress size={16} color="inherit" />
                      : <RateReviewIcon sx={{ fontSize: 18 }} />
                  }
                  onClick={() => void handleSendToReviewAndCurate({ scope: 'toolbar', documentIds: sendableDocumentIds })}
                  sx={tactileButtonSx}
                >
                  {isSendingBatchToCuration
                    ? 'Sending to Review & Curate…'
                    : `Send to Review & Curate (${sendableCount})`}
                </Button>
              )}
              {hasPreparedSessions && activeBatchId && (
                <Button
                  type="button"
                  variant="contained"
                  size="small"
                  startIcon={<RateReviewIcon sx={{ fontSize: 18 }} />}
                  onClick={() => navigate(`/curation?flow_run_id=${encodeURIComponent(activeBatchId)}`)}
                >
                  {`Open Review & Curate Queue (${preparedSessionCount}) →`}
                </Button>
              )}
              <Button
                type="button"
                variant="outlined"
                color="error"
                size="small"
                startIcon={<CancelIcon sx={{ fontSize: 18 }} />}
                onClick={handleCancelBatch}
              >
                Cancel batch
              </Button>
            </>
          )}

          {isTerminal && (
            <>
              <Button
                type="button"
                variant={!hasPreparedSessions && !hasDownloadableFiles ? 'contained' : 'outlined'}
                size="small"
                startIcon={<AddIcon sx={{ fontSize: 18 }} />}
                onClick={handleStartNewBatch}
                sx={hasPreparedSessions || hasDownloadableFiles ? tactileButtonSx : undefined}
              >
                New batch
              </Button>
              {(hasDownloadableFiles || !hasPreparedSessions) && (
                <Button
                  type="button"
                  variant={hasDownloadableFiles && !hasPreparedSessions ? 'contained' : 'outlined'}
                  size="small"
                  startIcon={<DownloadIcon sx={{ fontSize: 18 }} />}
                  disabled={!hasDownloadableFiles}
                  onClick={handleDownloadZip}
                  sx={hasDownloadableFiles && !hasPreparedSessions ? undefined : tactileButtonSx}
                >
                  Download ZIP
                </Button>
              )}
              {sendableCount > 0 && activeBatchId && (
                <Button
                  type="button"
                  variant="outlined"
                  size="small"
                  disabled={isToolbarSendToCurationDisabled}
                  startIcon={
                    isSendingBatchToCuration
                      ? <CircularProgress size={16} color="inherit" />
                      : <RateReviewIcon sx={{ fontSize: 18 }} />
                  }
                  onClick={() => void handleSendToReviewAndCurate({ scope: 'toolbar', documentIds: sendableDocumentIds })}
                  sx={tactileButtonSx}
                >
                  {isSendingBatchToCuration
                    ? 'Sending to Review & Curate…'
                    : `Send to Review & Curate (${sendableCount})`}
                </Button>
              )}
              {hasPreparedSessions && activeBatchId && (
                <Button
                  type="button"
                  variant="contained"
                  size="small"
                  startIcon={<RateReviewIcon sx={{ fontSize: 18 }} />}
                  onClick={() => navigate(`/curation?flow_run_id=${encodeURIComponent(activeBatchId)}`)}
                >
                  {`Open Review & Curate Queue (${preparedSessionCount}) →`}
                </Button>
              )}
            </>
          )}
        </Box>
      </Box>

      {/* Row 2: Compact 42px Context & Scope Subbar */}
      <Box
        sx={{
          minHeight: 42,
          px: 2,
          py: 0.75,
          borderBottom: 1,
          borderColor: 'divider',
          bgcolor: theme.palette.mode === 'dark'
            ? alpha(theme.palette.background.paper, 0.55)
            : alpha(theme.palette.background.paper, 0.85),
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 1.5,
          flexWrap: 'wrap',
          flexShrink: 0,
        }}
      >
        {/* Left: Metadata summary + context controls */}
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, flexWrap: 'wrap', minWidth: 0 }}>
          {isSetup && (
            <>
              <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
                {batchState.documents.length === 0
                  ? '0 papers selected'
                  : anyFilesLoading
                    ? `${batchState.documents.length} ${batchState.documents.length === 1 ? 'paper' : 'papers'} · Loading files…`
                    : anyFilesError
                      ? `${batchState.documents.length} ${batchState.documents.length === 1 ? 'paper' : 'papers'} · File list unavailable`
                      : formatRunCountSummary(runnableDocumentCount, batchState.documents.length)}
              </Typography>
              {isFlowValid && flowCapabilitySummary && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>
                    ·
                  </Typography>
                  <Typography
                    variant="body2"
                    sx={{
                      fontSize: '0.8125rem',
                      color: theme.palette.mode === 'dark' ? theme.palette.success.light : theme.palette.success.dark,
                    }}
                  >
                    {flowCapabilitySummary}
                  </Typography>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>
                    ·
                  </Typography>
                  <Box sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.75 }}>
                    <FormControlLabel
                      sx={{
                        m: 0,
                        '& .MuiFormControlLabel-label': {
                          fontSize: '0.8125rem',
                          color: flowIncludesCurationHandoff ? 'text.secondary' : 'text.primary',
                          fontWeight: 500,
                        },
                      }}
                      control={(
                        <Switch
                          size="small"
                          checked={flowIncludesCurationHandoff ? true : sendToCuration}
                          disabled={flowIncludesCurationHandoff || isStartingBatch}
                          onChange={(_event, checked) => setSendToCuration(checked)}
                          slotProps={{ input: { 'aria-label': 'Also send to Review & Curate' } }}
                        />
                      )}
                      label="Also send to Review & Curate"
                    />
                    {flowIncludesCurationHandoff && (
                      <Box
                        component="span"
                        data-testid="included-in-flow-pill"
                        sx={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          height: 22,
                          px: 1,
                          borderRadius: '999px',
                          border: `1px solid ${alpha(theme.palette.primary.main, 0.3)}`,
                          backgroundColor: alpha(
                            theme.palette.primary.main,
                            theme.palette.mode === 'dark' ? 0.14 : 0.08,
                          ),
                          color: theme.palette.mode === 'dark'
                            ? theme.palette.primary.light
                            : theme.palette.primary.dark,
                          fontSize: '0.6875rem',
                          fontWeight: 500,
                          lineHeight: 1,
                          whiteSpace: 'nowrap',
                          cursor: 'default',
                        }}
                      >
                        Included in flow
                      </Box>
                    )}
                  </Box>
                </>
              )}
              <Button
                type="button"
                variant="outlined"
                size="small"
                startIcon={<ChangePapersIcon sx={{ fontSize: 16 }} />}
                onClick={handleChangeDocuments}
                disabled={isStartingBatch}
                sx={tactileButtonSx}
              >
                Change papers
              </Button>
            </>
          )}

          {isRunning && (
            <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
              <Box component="span" sx={{ color: 'text.primary', fontWeight: 500 }}>
                {processedCount} / {batchState.totalCount}
              </Box>
              {' '}· {Math.round(progressPercent)}%
              {batchState.skippedCount > 0 ? ` · ${batchState.skippedCount} skipped` : ''}
              {batchState.failedCount > 0 ? ` · ${batchState.failedCount} failed` : ''}
              {resolvedFlowName ? ` · Flow: ${resolvedFlowName}` : ''}
            </Typography>
          )}

          {isTerminal && (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
              <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
                Flow: {resolvedFlowName || 'Unknown'}
              </Typography>
              <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>
                ·
              </Typography>
              <Typography
                variant="body2"
                sx={{
                  fontSize: '0.8125rem',
                  fontWeight: 500,
                  color: batchState.completedCount > 0
                    ? (theme.palette.mode === 'dark' ? theme.palette.success.light : theme.palette.success.dark)
                    : 'text.secondary',
                }}
              >
                {batchState.completedCount} successful
              </Typography>
              {batchState.reviewPendingCount > 0 && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>·</Typography>
                  <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark }}>
                    {batchState.reviewPendingCount} awaiting review
                  </Typography>
                </>
              )}
              {batchState.reviewExhaustedCount > 0 && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>·</Typography>
                  <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark }}>
                    {batchState.reviewExhaustedCount} review limits reached
                  </Typography>
                </>
              )}
              {batchState.interruptedCount > 0 && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>·</Typography>
                  <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: theme.palette.mode === 'dark' ? theme.palette.warning.light : theme.palette.warning.dark }}>
                    {batchState.interruptedCount} interrupted
                  </Typography>
                </>
              )}
              {batchState.skippedCount > 0 && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>·</Typography>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }}>
                    {batchState.skippedCount} skipped
                  </Typography>
                </>
              )}
              {batchState.failedCount > 0 && (
                <>
                  <Typography variant="body2" color="text.secondary" sx={{ fontSize: '0.8125rem' }} aria-hidden>·</Typography>
                  <Typography variant="body2" sx={{ fontSize: '0.8125rem', color: theme.palette.mode === 'dark' ? theme.palette.error.light : theme.palette.error.dark }}>
                    {batchState.failedCount} failed
                  </Typography>
                </>
              )}
            </Box>
          )}
        </Box>

        {/* Right: Segmented Reading-Scope Control (Setup) or Set-Aside Trigger (Completed) */}
        {isSetup && batchState.documents.length > 0 && (
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <Typography variant="caption" color="text.secondary" sx={{ fontWeight: 500 }}>
              Reading scope
            </Typography>
            <Box
              role="group"
              aria-label="Reading scope for all papers"
              sx={{
                display: 'inline-flex',
                alignItems: 'center',
                p: '2px',
                borderRadius: '6px',
                border: 1,
                borderColor: 'divider',
                backgroundColor: theme.palette.mode === 'dark'
                  ? alpha(theme.palette.common.white, 0.03)
                  : alpha(theme.palette.text.primary, 0.03),
              }}
            >
              {readingScopeOptions.map((option) => {
                const isSelected = activeReadingShortcut === option.key;
                return (
                  <Button
                    key={option.key}
                    type="button"
                    size="small"
                    variant="text"
                    disabled={shortcutsDisabled}
                    aria-pressed={isSelected}
                    onClick={() => handleApplyReadingShortcut(option.key)}
                    sx={{
                      minWidth: 0,
                      minHeight: 24,
                      height: 24,
                      px: 1.25,
                      py: 0,
                      borderRadius: '4px',
                      fontSize: '0.75rem',
                      fontWeight: isSelected ? 600 : 500,
                      color: isSelected
                        ? (theme.palette.mode === 'dark' ? theme.palette.primary.light : theme.palette.primary.dark)
                        : 'text.secondary',
                      backgroundColor: isSelected
                        ? (theme.palette.mode === 'dark'
                          ? alpha(theme.palette.primary.main, 0.2)
                          : theme.palette.background.paper)
                        : 'transparent',
                      boxShadow: isSelected && theme.palette.mode === 'light'
                        ? `0 1px 2px ${alpha(theme.palette.text.primary, 0.1)}`
                        : 'none',
                      '&:hover': {
                        backgroundColor: isSelected
                          ? (theme.palette.mode === 'dark'
                            ? alpha(theme.palette.primary.main, 0.26)
                            : theme.palette.background.paper)
                          : theme.palette.action.hover,
                        color: isSelected
                          ? (theme.palette.mode === 'dark' ? theme.palette.primary.light : theme.palette.primary.dark)
                          : 'text.primary',
                      },
                    }}
                  >
                    {option.label}
                  </Button>
                );
              })}
            </Box>
          </Box>
        )}

        {isTerminal && setAsideTotal > 0 && (
          <Button
            type="button"
            size="small"
            variant="outlined"
            color={setAsideAnyLeftOut ? 'warning' : 'inherit'}
            startIcon={<InfoOutlinedIcon sx={{ fontSize: 16 }} />}
            onClick={() => openSetAsideViewer(setAsideDocuments)}
            sx={(t) => ({
              ...getTactileButtonSx(t),
              ...(setAsideAnyLeftOut
                ? {
                    borderColor: alpha(t.palette.warning.main, 0.5),
                    color: t.palette.mode === 'dark' ? t.palette.warning.light : t.palette.warning.dark,
                    backgroundColor: alpha(t.palette.warning.main, t.palette.mode === 'dark' ? 0.12 : 0.08),
                    '&:hover': {
                      borderColor: t.palette.warning.main,
                      backgroundColor: alpha(t.palette.warning.main, t.palette.mode === 'dark' ? 0.18 : 0.14),
                    },
                  }
                : {}),
            })}
          >
            {setAsideChipLabel}
          </Button>
        )}
      </Box>

      {/* Running Progress Bar */}
      {isRunning && (
        <LinearProgress
          variant="determinate"
          value={progressPercent}
          sx={{ height: 3, flexShrink: 0 }}
        />
      )}

      {/* Main Split Workspace: Full-Width Paper Queue + Collapsible Right Audit Drawer */}
      <Box sx={{ flex: 1, minHeight: 0, display: 'flex', overflow: 'hidden' }}>
        {/* Primary Paper Queue Column */}
        <Box
          sx={{
            flex: 1,
            minWidth: 0,
            minHeight: 0,
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
          }}
        >
          {/* Unified Notice Strip (auto-hidden when healthy) */}
          {hasActiveNotices && (
            <Box
              sx={{
                px: 2,
                pt: 1.5,
                pb: 0.5,
                display: 'flex',
                flexDirection: 'column',
                gap: 1,
                flexShrink: 0,
              }}
            >
              {isSetup && flowLoadError && (
                <Alert severity="error" sx={{ py: 0.5 }}>
                  {flowLoadError}
                </Alert>
              )}

              {isFlowInvalid && batchState.flowValidation && (
                <Alert severity="error" sx={{ py: 0.5 }}>
                  {batchState.flowValidation.errors.map((err, i) => (
                    <Box key={i}>{err}</Box>
                  ))}
                </Alert>
              )}

              {isSetup && anyFilesError && (
                <Alert severity="error" sx={{ py: 0.5 }}>
                  Could not load files for one or more selected papers. Retry before starting.
                </Alert>
              )}

              {isSetup && setupPendingPapersCount > 0 && (
                <Alert
                  severity="warning"
                  data-testid="batch-setup-pending-supplements-alert"
                  sx={{ py: 0.5 }}
                >
                  {setupPendingPapersCount === 1
                    ? '1 paper in this batch still has pending supplements. Running now will only read files that are already ready.'
                    : `${setupPendingPapersCount} papers in this batch still have pending supplements. Running now will only read files that are already ready.`}
                </Alert>
              )}

              {!isSetup && activeCurationSendSummary && (
                <Alert
                  severity={activeCurationSendSummary.severity}
                  data-testid="batch-curation-send-summary-alert"
                  onClose={() => {
                    setBatchCurationSendSummary(null);
                    setDismissedDerivedCurationSummaryKey(derivedCurationSummaryKey);
                  }}
                  sx={{ py: 0.5 }}
                >
                  {activeCurationSendSummary.message}
                </Alert>
              )}

              {isTerminal && setAsideDocuments.length > 1 && (
                <Alert
                  severity={setAsideAnyLeftOut ? 'warning' : 'info'}
                  sx={{ py: 0.5, alignItems: 'center' }}
                  action={
                    <Button
                      type="button"
                      size="small"
                      variant="outlined"
                      color={setAsideAnyLeftOut ? 'warning' : 'primary'}
                      onClick={() => openSetAsideViewer(setAsideDocuments)}
                      sx={{ whiteSpace: 'nowrap' }}
                    >
                      View all set-aside records
                    </Button>
                  }
                >
                  <Box component="span" sx={{ fontWeight: 600 }}>
                    {recordCountText(setAsideTotal)} set aside in {setAsideDocuments.length} papers.
                  </Box>
                  {setAsideSummarySentence && ` ${setAsideSummarySentence}`}
                </Alert>
              )}
            </Box>
          )}

          {/* Queue Body: Centered Empty State or Full-Width 5-Column Paper Table */}
          {isSetup && batchState.documents.length === 0 ? (
            <Box
              sx={{
                flex: 1,
                minHeight: 0,
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                textAlign: 'center',
                px: 3,
                py: 4,
              }}
            >
              <Box
                sx={{
                  width: 48,
                  height: 48,
                  borderRadius: '50%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  bgcolor: alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.14 : 0.1),
                  color: theme.palette.mode === 'dark' ? theme.palette.primary.light : theme.palette.primary.main,
                  mb: 2,
                }}
              >
                <DocumentIcon sx={{ fontSize: 20 }} />
              </Box>
              <Typography variant="h6" sx={{ fontWeight: 600, fontSize: '1rem', mb: 0.5 }}>
                No documents selected
              </Typography>
              <Typography variant="body2" color="text.secondary" sx={{ maxWidth: 420, mb: 2.5 }}>
                Choose papers from Documents to configure reading scope and run a batch flow.
              </Typography>
              <Button
                type="button"
                variant="contained"
                size="medium"
                startIcon={<AddIcon sx={{ fontSize: 18 }} />}
                onClick={handleChangeDocuments}
              >
                Select documents
              </Button>
            </Box>
          ) : (
            <Box
              sx={{
                flex: 1,
                minHeight: 0,
                px: 2,
                py: 1.5,
                display: 'flex',
                flexDirection: 'column',
              }}
            >
              <TableContainer
                component={Paper}
                variant="outlined"
                sx={{
                  maxHeight: '100%',
                  overflow: 'auto',
                  borderColor: 'divider',
                  borderRadius: '8px',
                }}
              >
                <Table
                  stickyHeader
                  size="small"
                  aria-label="Batch paper queue"
                  sx={{
                    width: '100%',
                    borderCollapse: 'separate',
                  }}
                >
                  <TableHead>
                    <TableRow>
                      <TableCell
                        sx={{
                          width: 148,
                          bgcolor: 'background.paper',
                          color: 'text.secondary',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                          py: 1.125,
                          px: 1.5,
                          borderBottom: 1,
                          borderColor: 'divider',
                        }}
                      >
                        Status
                      </TableCell>
                      <TableCell
                        sx={{
                          minWidth: 240,
                          bgcolor: 'background.paper',
                          color: 'text.secondary',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                          py: 1.125,
                          px: 1.5,
                          borderBottom: 1,
                          borderColor: 'divider',
                        }}
                      >
                        Paper
                      </TableCell>
                      <TableCell
                        sx={{
                          width: 230,
                          bgcolor: 'background.paper',
                          color: 'text.secondary',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                          py: 1.125,
                          px: 1.5,
                          borderBottom: 1,
                          borderColor: 'divider',
                        }}
                      >
                        Reading
                      </TableCell>
                      <TableCell
                        sx={{
                          minWidth: 240,
                          bgcolor: 'background.paper',
                          color: 'text.secondary',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                          py: 1.125,
                          px: 1.5,
                          borderBottom: 1,
                          borderColor: 'divider',
                        }}
                      >
                        Progress / Output
                      </TableCell>
                      <TableCell
                        align="right"
                        sx={{
                          width: 220,
                          bgcolor: 'background.paper',
                          color: 'text.secondary',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                          py: 1.125,
                          px: 1.5,
                          borderBottom: 1,
                          borderColor: 'divider',
                        }}
                      >
                        Actions
                      </TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {batchState.documents.map((doc) => {
                      const fileState = filesByDocId[doc.document_id];
                      const isFileLoading = !fileState || fileState.status === 'loading';
                      const fileError = fileState?.status === 'error' ? fileState.error : null;
                      const readyFiles = fileState?.status === 'ready' ? fileState.readyFiles : [];
                      const pendingSupplements = fileState?.status === 'ready' ? fileState.pendingSupplements : [];
                      const selectedIds = selectedFileIdsByDocId[doc.document_id] ?? [];
                      const skipWarning = fileState?.status === 'ready'
                        ? getSetupSkipWarning(
                          readyFiles,
                          selectedIds,
                          clearedBySupplementsOnlyDocIds.has(doc.document_id),
                        )
                        : null;
                      const setupMeta = isSetup
                        ? { isFileLoading, fileError, readyFiles, pendingSupplements, selectedIds, skipWarning }
                        : undefined;
                      const statusPill = getDocumentStatusPill(doc, setupMeta);
                      const isProcessingRow = doc.status === 'processing';
                      const isSkippedRow = doc.status === 'skipped' || Boolean(setupMeta?.skipWarning);

                      return (
                        <TableRow
                          key={doc.id}
                          hover
                          sx={{
                            backgroundColor: isProcessingRow
                              ? alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.08 : 0.04)
                              : undefined,
                            '&:last-child td': {
                              borderBottom: 0,
                            },
                          }}
                        >
                          {/* 1. Status */}
                          <TableCell sx={{ verticalAlign: 'top', py: 1.25, px: 1.5, whiteSpace: 'nowrap' }}>
                            <StatusPill
                              tone={statusPill.tone}
                              label={statusPill.label}
                              pulse={statusPill.pulse}
                            />
                          </TableCell>

                          {/* 2. Paper */}
                          <TableCell sx={{ verticalAlign: 'top', py: 1.25, px: 1.5 }}>
                            <Typography
                              variant="body2"
                              sx={{
                                fontWeight: 500,
                                fontSize: '0.875rem',
                                lineHeight: 1.35,
                                color: isSkippedRow ? 'text.secondary' : 'text.primary',
                                overflowWrap: 'anywhere',
                              }}
                            >
                              {doc.title}
                            </Typography>
                            <Box
                              sx={{
                                display: 'flex',
                                alignItems: 'center',
                                gap: 0.75,
                                mt: 0.25,
                                fontFamily: MONO_FONT_FAMILY,
                                fontSize: '0.75rem',
                                color: 'text.secondary',
                                flexWrap: 'wrap',
                              }}
                            >
                              <Box component="span">{doc.document_id}</Box>
                              {doc.processing_time_ms != null && (
                                <>
                                  <Box component="span" aria-hidden>·</Box>
                                  <Box component="span">{doc.processing_time_ms}ms</Box>
                                </>
                              )}
                            </Box>
                          </TableCell>

                          {/* 3. Reading */}
                          <TableCell sx={{ verticalAlign: 'top', py: 1.25, px: 1.5 }}>
                            {renderReadingCell(doc, setupMeta)}
                          </TableCell>

                          {/* 4. Progress / Output */}
                          <TableCell sx={{ verticalAlign: 'top', py: 1.25, px: 1.5 }}>
                            {renderDocumentOutputCell(doc, setupMeta)}
                          </TableCell>

                          {/* 5. Actions */}
                          <TableCell align="right" sx={{ verticalAlign: 'top', py: 1.25, px: 1.5, whiteSpace: 'nowrap' }}>
                            <Box sx={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'flex-end', gap: 0.75 }}>
                              {doc.status === 'completed' && activeBatchId && (
                                doc.review_session_ids.length > 0 ? (
                                  <AuthoritativeReviewAndCurateButton
                                    authoritativeReviewSessionIds={doc.review_session_ids}
                                    documentId={doc.document_id}
                                    flowRunId={doc.flow_run_id ?? activeBatchId}
                                    queueFlowRunId={activeBatchId}
                                    originSessionId={doc.origin_session_id}
                                    adapterKeys={doc.adapter_keys}
                                    label={
                                      doc.review_session_ids.length === 1
                                        ? 'Open in Review & Curate →'
                                        : 'Open in Review & Curate'
                                    }
                                    iconOnly={false}
                                    variant="outlined"
                                    size="small"
                                    sx={(t) => ({
                                      ...getTactileButtonSx(t),
                                      borderColor: alpha(t.palette.primary.main, 0.45),
                                      color: t.palette.mode === 'dark' ? t.palette.primary.light : t.palette.primary.dark,
                                    })}
                                  />
                                ) : hasSendableExtractedRecords(doc) ? (
                                  <Button
                                    type="button"
                                    variant="outlined"
                                    size="small"
                                    disabled={isSendingBatchToCuration || sendingCurationDocIds.has(doc.document_id)}
                                    startIcon={
                                      sendingCurationDocIds.has(doc.document_id)
                                        ? <CircularProgress size={14} color="inherit" />
                                        : <RateReviewIcon sx={{ fontSize: 16 }} />
                                    }
                                    onClick={() => void handleSendToReviewAndCurate({ scope: 'row', documentId: doc.document_id })}
                                    sx={tactileButtonSx}
                                  >
                                    {sendingCurationDocIds.has(doc.document_id)
                                      ? 'Sending…'
                                      : 'Send to Review & Curate'}
                                  </Button>
                                ) : null
                              )}
                              <Tooltip title="Paper actions">
                                <IconButton
                                  size="small"
                                  onClick={(e) => handleDocumentMenuOpen(e, doc)}
                                  aria-label="document actions"
                                  sx={tactileIconButtonSx}
                                >
                                  <MoreVertIcon sx={{ fontSize: 16 }} />
                                </IconButton>
                              </Tooltip>
                            </Box>
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </TableContainer>
            </Box>
          )}

          {/* Compact Recent Batches Footer Strip (Setup only, auto-hidden when empty) */}
          {isSetup && recentBatches.length > 0 && (
            <Box
              component="section"
              aria-label="Recent batches"
              sx={{
                borderTop: 1,
                borderColor: 'divider',
                bgcolor: 'background.paper',
                px: 2,
                py: 1.25,
                flexShrink: 0,
              }}
            >
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ display: 'block', fontWeight: 600, mb: 0.75 }}
              >
                Recent batches
              </Typography>
              <Box
                sx={{
                  display: 'flex',
                  gap: 1,
                  overflowX: 'auto',
                  pb: 0.25,
                }}
              >
                {recentBatches.map((batch) => {
                  const recentPill = getRecentBatchPillProps(batch.status);
                  return (
                    <ButtonBase
                      key={batch.id}
                      disabled={isStartingBatch}
                      aria-disabled={isStartingBatch || undefined}
                      onClick={() => {
                        if (!isStartingBatch) {
                          void handleViewRecentBatch(batch.id);
                        }
                      }}
                      sx={{
                        display: 'flex',
                        flexDirection: 'column',
                        alignItems: 'flex-start',
                        gap: 0.5,
                        px: 1.25,
                        py: 0.75,
                        minWidth: 210,
                        maxWidth: 260,
                        flexShrink: 0,
                        borderRadius: '6px',
                        border: 1,
                        borderColor: 'divider',
                        bgcolor: theme.palette.mode === 'dark'
                          ? alpha(theme.palette.common.white, 0.03)
                          : theme.palette.background.default,
                        textAlign: 'left',
                        opacity: isStartingBatch ? 0.6 : 1,
                        transition: 'border-color 150ms ease, background-color 150ms ease',
                        '&:hover': isStartingBatch
                          ? undefined
                          : {
                              bgcolor: 'action.hover',
                              borderColor: alpha(theme.palette.primary.main, 0.45),
                            },
                        '&:focus-visible': {
                          outline: `2px solid ${theme.palette.primary.main}`,
                          outlineOffset: 2,
                        },
                      }}
                    >
                      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1, width: '100%' }}>
                        <Typography variant="body2" noWrap sx={{ fontWeight: 500, fontSize: '0.8125rem' }}>
                          {batch.flow_name || `Batch ${batch.id.slice(0, 8)}`}
                        </Typography>
                        <StatusPill tone={recentPill.tone} label={recentPill.label} />
                      </Box>
                      <Typography variant="caption" color="text.secondary" noWrap sx={{ width: '100%' }}>
                        {batch.completed_documents}/{batch.total_documents} docs
                        {batch.skipped_documents > 0 ? ` · ${batch.skipped_documents} skipped` : ''}
                        {' · '}
                        {new Date(batch.created_at).toLocaleDateString()}
                      </Typography>
                    </ButtonBase>
                  );
                })}
              </Box>
            </Box>
          )}
        </Box>

        {/* Collapsible Right Drawer: Audit Log */}
        {auditDrawerOpen && (
          <Box
            id="batch-audit-drawer"
            component="aside"
            aria-label="Audit Log"
            sx={{
              width: { xs: '100%', sm: '45vw', md: 350 },
              maxWidth: '100%',
              flexShrink: 0,
              minHeight: 0,
              display: 'flex',
              flexDirection: 'column',
              borderLeft: 1,
              borderColor: 'divider',
              bgcolor: 'background.paper',
            }}
          >
            <Box
              sx={{
                minHeight: 44,
                px: 1.5,
                borderBottom: 1,
                borderColor: 'divider',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 1,
                flexShrink: 0,
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, minWidth: 0 }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                  Audit Log
                </Typography>
                {isRunning ? (
                  <StatusPill tone="primary" label="Live" pulse />
                ) : (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontFamily: MONO_FONT_FAMILY }}
                  >
                    {auditEvents.length} {auditEvents.length === 1 ? 'event' : 'events'}
                  </Typography>
                )}
              </Box>
              <Tooltip title="Close audit log">
                <IconButton
                  size="small"
                  aria-label="Close audit log"
                  onClick={() => setAuditDrawerOpen(false)}
                  sx={tactileIconButtonSx}
                >
                  <CloseIcon sx={{ fontSize: 16 }} />
                </IconButton>
              </Tooltip>
            </Box>
            <Box sx={{ flex: 1, minHeight: 0 }}>
              <AuditPanel
                sessionId={activeBatchId}
                sseEvents={[]}
                eventStreamVersion={0}
                durableReconciliationVersion={0}
                initialEvents={auditEvents}
                onClear={() => {
                  replaceAuditEvents([]);
                  if (activeBatchId) {
                    clearAuditEventsFromStorage(activeBatchId);
                  }
                }}
                onStop={handleCancelBatch}
                isStreaming={isRunning}
              />
            </Box>
          </Box>
        )}
      </Box>

      {/* Toast Notification */}
      <Snackbar
        open={snackbar.open}
        autoHideDuration={5000}
        onClose={() => setSnackbar(prev => ({ ...prev, open: false }))}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
      >
        <Alert
          onClose={() => setSnackbar(prev => ({ ...prev, open: false }))}
          severity={snackbar.severity}
          variant="filled"
        >
          {snackbar.message}
        </Alert>
      </Snackbar>

      {/* Document Actions Menu */}
      <Menu
        anchorEl={menuAnchorEl}
        open={Boolean(menuAnchorEl)}
        onClose={handleDocumentMenuClose}
        anchorOrigin={{
          vertical: 'bottom',
          horizontal: 'right',
        }}
        transformOrigin={{
          vertical: 'top',
          horizontal: 'right',
        }}
      >
        <MenuItem onClick={handleProvideFeedback}>
          <RateReviewIcon sx={{ fontSize: 16, mr: 1 }} />
          Provide Feedback
        </MenuItem>
        <Divider />
        <MenuItem onClick={handleCopyTraceId}>
          <ContentCopyIcon sx={{ fontSize: 16, mr: 1 }} />
          Copy Trace ID
        </MenuItem>
      </Menu>

      {/* Read-only viewer of records the review set aside */}
      <SetAsideRecordsDialog
        open={setAsideViewer.open && setAsidePapers.length > 0}
        onClose={() => setSetAsideViewer((current) => ({ ...current, open: false }))}
        flowName={resolvedFlowName || 'Unknown'}
        papers={setAsidePapers}
      />

      {/* Feedback Dialog */}
      <FeedbackDialog
        open={feedbackDialogOpen}
        onClose={handleFeedbackDialogClose}
        sessionId={activeBatchId}
        traceIds={feedbackDocument?.trace_id ? [feedbackDocument.trace_id] : []}
        curatorId={user?.email || 'unknown@example.com'}
        onSubmit={handleFeedbackSubmit}
      />
    </Box>
  );
};

export default BatchPage;
