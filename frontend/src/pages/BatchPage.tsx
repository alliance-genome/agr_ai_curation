import type {
  BatchDocumentProvenance,
  BatchDocumentResponse,
  BatchDocumentStatus,
  BatchFileRead,
  BatchListResponse,
  BatchOutputBranch,
  BatchResponse,
  BatchResultFile,
  BatchSummary,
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
import React, { useCallback, useRef, useState, useEffect } from 'react';
import {
  Box,
  Paper,
  Typography,
  Button,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Divider,
  FormControl,
  InputLabel,
  Select,
  MenuItem,
  Alert,
  LinearProgress,
  Chip,
  IconButton,
  Tooltip,
  Snackbar,
  Menu,
} from '@mui/material';
import {
  Description as DocumentIcon,
  PlayArrow as StartIcon,
  Stop as CancelIcon,
  Download as DownloadIcon,
  CheckCircle as SuccessIcon,
  Error as ErrorIcon,
  Schedule as PendingIcon,
  Refresh as ProcessingIcon,
  Add as AddIcon,
  MoreVert as MoreVertIcon,
  ContentCopy as ContentCopyIcon,
  RateReview as RateReviewIcon,
  InfoOutlined as InfoOutlinedIcon,
  Block as SkippedIcon,
  ExpandMore as ExpandMoreIcon,
  ExpandLess as ExpandLessIcon,
} from '@mui/icons-material';
import { useLocation, useNavigate } from 'react-router-dom';
import AuditPanel from '../components/AuditPanel';
import { AuditEvent, AuditEventType } from '../types/AuditEvent';
import { generateAuditEventId } from '../utils/auditHelpers';
import FeedbackDialog from '../components/Chat/FeedbackDialog';
import { submitFeedback } from '../services/feedbackService';
import { useAuth } from '../contexts/AuthContext';
import AuthoritativeReviewAndCurateButton from '@/features/curation/components/AuthoritativeReviewAndCurateButton';
import { listFlows, type FlowSummaryResponse } from '@/services/agentStudioService';
import { buildBatchAuditStorageKey } from '@/lib/aiCurationLocalCache';
import { safeGetJson, safeRemoveItem, safeSetJson } from '@/lib/browserStorage';
import FileReadingMenu, { getReadyViewerFiles } from '@/components/documents/FileReadingMenu';
import { fetchViewerFiles, type ViewerFile } from '@/components/pdfViewer/viewerFiles';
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
  type: AuditEventType | 'CURATION_HANDOFF_READY' | 'RUN_STARTED' | 'BATCH_STREAM_COMPLETE';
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
}

export function mapBatchDocument(doc: BatchDocumentResponse): BatchDocument {
  return {
    id: doc.id,
    document_id: doc.document_id,
    title: doc.document_title || `Document ${doc.position + 1}`,
    status: doc.status,
    selected_file_ids: parseOptionalSelectedFileIds(doc.selected_file_ids, `Batch document ${doc.document_id}`) ?? null,
    files_read: parseOptionalFilesRead(doc.files_read, `Batch document ${doc.document_id}`) ?? null,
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
  error: string | null;
}

interface BatchState {
  status: BatchStatus;
  documents: BatchDocument[];
  selectedFlowId: string | null;
  flowValidation: { valid: boolean; errors: string[] } | null;
  completedCount: number;
  failedCount: number;
  skippedCount: number;
  reviewPendingCount: number;
  reviewExhaustedCount: number;
  interruptedCount: number;
  totalCount: number;
}

const BatchPage: React.FC = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const { user } = useAuth();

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
    flowValidation: null,
    completedCount: 0,
    failedCount: 0,
    skippedCount: 0,
    reviewPendingCount: 0, reviewExhaustedCount: 0, interruptedCount: 0,
    totalCount: selectedDocuments.length,
  });

  // Keep latest hydrated documents available to SSE audit handlers without tearing down EventSource
  const batchDocumentsRef = useRef<BatchDocument[]>(batchState.documents);
  batchDocumentsRef.current = batchState.documents;

  // Per-paper ready files & Reading selection state in Batch Setup
  const [filesByDocId, setFilesByDocId] = useState<Record<string, SetupDocumentFilesState>>({});
  const [selectedFileIdsByDocId, setSelectedFileIdsByDocId] = useState<Record<string, string[]>>({});
  const [clearedBySupplementsOnlyDocIds, setClearedBySupplementsOnlyDocIds] = useState<Set<string>>(() => new Set());
  const [isStartingBatch, setIsStartingBatch] = useState(false);

  // Track in-flight Recent Batch detail fetches so Start Batch / Start New Batch / unmount supersede stale responses
  const recentBatchRequestSeqRef = useRef(0);
  const recentBatchAbortControllerRef = useRef<AbortController | null>(null);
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
    return () => {
      isMountedRef.current = false;
      for (const controller of controllers.values()) {
        controller.abort();
      }
      controllers.clear();
      requestedIds.clear();
      invalidatePendingRecentBatchRequest();
    };
  }, [invalidatePendingRecentBatchRequest]);

  const loadDocumentFiles = useCallback(async (docId: string) => {
    const existingController = fileFetchControllersRef.current.get(docId);
    if (existingController) {
      existingController.abort();
    }
    const controller = new AbortController();
    fileFetchControllersRef.current.set(docId, controller);

    setFilesByDocId((prev) => ({
      ...prev,
      [docId]: {
        status: 'loading',
        files: prev[docId]?.files ?? [],
        readyFiles: prev[docId]?.readyFiles ?? [],
        error: null,
      },
    }));

    try {
      const payload = await fetchViewerFiles(docId, controller.signal);
      if (!isMountedRef.current || controller.signal.aborted) {
        return;
      }
      const readyFiles = getReadyViewerFiles(payload.files);
      setFilesByDocId((prev) => ({
        ...prev,
        [docId]: {
          status: 'ready',
          files: payload.files,
          readyFiles,
          error: null,
        },
      }));
      setSelectedFileIdsByDocId((prev) => ({
        ...prev,
        [docId]: reconcileSelectedFileIds(readyFiles, prev[docId]),
      }));
    } catch (error) {
      if (!isMountedRef.current || controller.signal.aborted) {
        return;
      }
      console.error(`Failed to load files for document ${docId}:`, error);
      setFilesByDocId((prev) => ({
        ...prev,
        [docId]: {
          status: 'error',
          files: [],
          readyFiles: [],
          error: error instanceof Error ? error.message : 'Failed to load paper files',
        },
      }));
    } finally {
      if (fileFetchControllersRef.current.get(docId) === controller) {
        fileFetchControllersRef.current.delete(docId);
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

    for (const doc of batchState.documents) {
      const fileState = filesByDocId[doc.document_id];
      const readyFiles = fileState?.status === 'ready' ? fileState.readyFiles : [];
      const nextIds = selectFileIdsForShortcut(readyFiles, shortcut);
      nextSelections[doc.document_id] = nextIds;
      if (shortcut === 'supplements_only' && nextIds.length === 0) {
        nextClearedBySupplementsOnly.add(doc.document_id);
      }
    }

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
    setBatchState(prev => ({
      ...prev,
      selectedFlowId: flowId,
      flowValidation: null,
    }));

    if (flowId) {
      try {
        const response = await fetch(`/api/flows/${flowId}/validate-batch`, {
          method: 'GET',
          credentials: 'include',
        });
        if (response.ok) {
          const validation = await response.json();
          setBatchState(prev => ({
            ...prev,
            flowValidation: validation,
          }));
        }
      } catch (error) {
        console.error('Failed to validate flow:', error);
        setBatchState(prev => ({
          ...prev,
          flowValidation: { valid: false, errors: ['Failed to validate flow'] },
        }));
      }
    }
  };

  const [activeBatchId, setActiveBatchId] = useState<string | null>(null);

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
            const setAside = readBatchSetAside(docStatus, data.review_details, docId);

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
              setBatchState(prev => ({
                ...prev,
                documents: prev.documents.map(d => d.document_id === handoffDocumentId
                  ? {
                      ...d,
                      adapter_keys: Array.isArray(handoff.adapter_keys) ? handoff.adapter_keys : [],
                      origin_session_id: data.origin_session_id ?? data.session_id ?? d.origin_session_id,
                      review_session_ids: Array.isArray(handoff.review_session_ids)
                        ? handoff.review_session_ids
                        : [],
                    }
                  : d),
              }));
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
  }, [activeBatchId, batchState.status, addAuditEvent]);

  // Auto-resume running batch on mount
  useEffect(() => {
    // Only auto-resume once, and only if we're not already viewing a batch
    if (hasAutoResumed || loadingRecentBatches || activeBatchId || batchState.status !== 'setup') {
      return;
    }

    // Find any running or pending batch
    const runningBatch = activeSummaries.find(b => b.status === 'running' || b.status === 'pending');
    if (runningBatch) {
      setHasAutoResumed(true);
      // Auto-resume this batch
      (async () => {
        try {
          const response = await fetch(`/api/batches/${runningBatch.id}`, {
            credentials: 'include',
          });
          if (!response.ok) return;
          const batch: BatchResponse = await response.json();

          setExpandedReadDocIds({});
          setActiveBatchId(runningBatch.id);
          setBatchState({
            status: batch.status === 'pending' ? 'running' : batch.status,
            documents: batch.documents.map(mapBatchDocument),
            selectedFlowId: batch.flow_id,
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
          console.error('Failed to auto-resume batch:', error);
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
        }),
      });

      if (!response.ok) {
        let message = 'Failed to start batch';
        try {
          const payload = await response.json();
          if (typeof payload?.detail === 'string' && payload.detail.trim()) {
            message = payload.detail;
          }
        } catch {
          // Keep fallback message.
        }
        throw new Error(message);
      }

      const batch = parseCreatedBatchResponse(await response.json());
      const mappedDocuments = batch.documents.map(mapBatchDocument);
      const runnableFromServer = Math.max(0, batch.total_documents - batch.skipped_documents);

      setExpandedReadDocIds({});
      setActiveBatchId(batch.id);
      setBatchState((prev) => ({
        ...prev,
        status: batch.status === 'pending' ? 'running' : batch.status,
        documents: mappedDocuments,
        selectedFlowId: batch.flow_id,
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
      // Set the active batch ID for downloads
      setActiveBatchId(batchId);

      // Update batch state with the loaded batch
      setBatchState({
        status: batch.status === 'pending' ? 'running' : batch.status,
        documents: batch.documents.map(mapBatchDocument),
        selectedFlowId: batch.flow_id,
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

  // Get status chip color for batch status
  const getBatchStatusColor = (status: string): 'default' | 'primary' | 'success' | 'error' | 'warning' => {
    switch (status) {
      case 'completed':
        return 'success';
      case 'running':
      case 'pending':
        return 'primary';
      case 'cancelled':
        return 'warning';
      default:
        return 'default';
    }
  };

  // Render document status icon
  const getStatusIcon = (status: DocumentStatus) => {
    switch (status) {
      case 'completed':
        return <SuccessIcon color="success" />;
      case 'failed':
        return <ErrorIcon color="error" />;
      case 'skipped':
        return <SkippedIcon color="disabled" />;
      case 'review_pending':
      case 'review_exhausted':
      case 'interrupted':
        return <PendingIcon color="warning" />;
      case 'processing':
        return <ProcessingIcon color="primary" sx={{ animation: 'spin 1s linear infinite' }} />;
      default:
        return <PendingIcon color="disabled" />;
    }
  };

  const reviewOutcomeLabel = (status: DocumentStatus): string | undefined => ({
    review_pending: 'Awaiting review — saved results retained',
    review_exhausted: 'Review limit reached — saved results retained',
    interrupted: 'Interrupted — saved results retained',
  } as Partial<Record<DocumentStatus, string>>)[status];
  const reviewedStopCount = batchState.reviewPendingCount + batchState.reviewExhaustedCount + batchState.interruptedCount;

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

  const renderSetAsideRowNotice = (doc: BatchDocument, summary: FlowSetAsideSummary) => {
    const leftOut = isLeftOutSomewhere(setAsidePlacement(summary));
    return (
      <Box sx={{ mt: 0.5 }}>
        {/* Right padding keeps the label clear of the row's action icons. */}
        <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5, pr: 9, color: leftOut ? 'warning.main' : 'text.secondary' }}>
          <InfoOutlinedIcon aria-hidden sx={{ fontSize: '0.95rem', mt: '2px' }} />
          <Typography variant="caption" sx={{ fontWeight: leftOut ? 600 : 400 }}>
            {setAsideFinishedLabel(summary)}
          </Typography>
        </Box>
        <Button
          size="small"
          variant={leftOut ? 'outlined' : 'text'}
          color={leftOut ? 'warning' : 'primary'}
          aria-label={`${summary.count === 1 ? 'View set-aside record' : 'View set-aside records'} for ${doc.title}`}
          onClick={() => openSetAsideViewer([doc])}
          sx={{ mt: 0.5, ml: 2.25, py: 0, textTransform: 'none', whiteSpace: 'nowrap' }}
        >
          {setAsideViewButtonLabel(summary)}
        </Button>
      </Box>
    );
  };

  const renderSkippedRowSecondary = (doc: BatchDocument) => (
    <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap', mt: 0.25, pr: 4 }}>
      <Chip
        label="Skipped"
        size="small"
        variant="outlined"
        sx={{ height: 20, fontSize: '0.7rem' }}
      />
      <Typography variant="caption" color="text.secondary">
        {doc.skip_reason?.trim() || DEFAULT_BATCH_SKIP_REASON}
      </Typography>
    </Box>
  );

  const renderFilesReadRowSection = (doc: BatchDocument) => {
    if (!canShowFilesReadProvenance(doc.status) || !Array.isArray(doc.files_read) || doc.files_read.length === 0) {
      return null;
    }
    const isExpanded = Boolean(expandedReadDocIds[doc.id]);
    const summaryLabel = formatFilesReadSummary(doc.files_read);
    return (
      <Box sx={{ mt: 0.5, pr: 9 }}>
        <Button
          type="button"
          size="small"
          variant="text"
          color="inherit"
          aria-expanded={isExpanded}
          onClick={() => toggleExpandedFilesRead(doc.id)}
          endIcon={isExpanded ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
          sx={{
            p: 0,
            minWidth: 0,
            minHeight: 0,
            textTransform: 'none',
            fontSize: '0.75rem',
            fontWeight: 400,
            color: 'text.secondary',
            justifyContent: 'flex-start',
            textAlign: 'left',
            '& .MuiButton-endIcon': { ml: 0.25 },
          }}
        >
          {summaryLabel}
        </Button>
        {isExpanded && (
          <Box
            component="ul"
            sx={{
              m: 0,
              mt: 0.25,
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
                sx={{ overflowWrap: 'anywhere', wordBreak: 'break-word' }}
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

  // Render setup panel (left side)
  const renderSetupPanel = () => {
    const shortcutsDisabled = batchState.documents.length === 0 || anyFilesLoading || anyFilesError || isStartingBatch;
    const startDisabled =
      !batchState.selectedFlowId
      || !batchState.flowValidation?.valid
      || batchState.documents.length === 0
      || anyFilesLoading
      || anyFilesError
      || runnableDocumentCount === 0
      || isStartingBatch;

    return (
      <Paper sx={{ p: 3, height: '100%', minHeight: 0, display: 'flex', flexDirection: 'column', overflowY: 'auto' }}>
        <Typography variant="h6" gutterBottom>
          Batch Setup
        </Typography>

        {/* Documents Section */}
        <Box sx={{ mb: 2.5, flexShrink: 0 }}>
          <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 1 }}>
            <Typography variant="subtitle2" sx={{
              color: "text.secondary"
            }}>
              Documents ({batchState.documents.length} selected)
            </Typography>
            <Button size="small" onClick={handleChangeDocuments} disabled={isStartingBatch}>
              Change
            </Button>
          </Box>

          {batchState.documents.length === 0 ? (
            <Alert severity="info" sx={{ mb: 2 }}>
              No documents selected. Go to the Documents page to select documents for batch processing.
              <Button
                size="small"
                startIcon={<AddIcon />}
                onClick={handleChangeDocuments}
                sx={{ mt: 1, display: 'block' }}
              >
                Select Documents
              </Button>
            </Alert>
          ) : (
            <>
              {/* Batch-wide Reading shortcuts */}
              <Box sx={{ mb: 1.5 }}>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: 'block', fontWeight: 600, mb: 0.75 }}
                >
                  Set for all papers
                </Typography>
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75 }}>
                  <Button
                    type="button"
                    size="small"
                    variant="outlined"
                    disabled={shortcutsDisabled}
                    onClick={() => handleApplyReadingShortcut('all')}
                    sx={{ textTransform: 'none', py: 0.25, px: 1, fontSize: '0.75rem' }}
                  >
                    All files
                  </Button>
                  <Button
                    type="button"
                    size="small"
                    variant="outlined"
                    disabled={shortcutsDisabled}
                    onClick={() => handleApplyReadingShortcut('main_only')}
                    sx={{ textTransform: 'none', py: 0.25, px: 1, fontSize: '0.75rem' }}
                  >
                    Main paper only
                  </Button>
                  <Button
                    type="button"
                    size="small"
                    variant="outlined"
                    disabled={shortcutsDisabled}
                    onClick={() => handleApplyReadingShortcut('supplements_only')}
                    sx={{ textTransform: 'none', py: 0.25, px: 1, fontSize: '0.75rem' }}
                  >
                    Supplements only
                  </Button>
                </Box>
                <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>
                  Shortcuts tick the menus below.
                </Typography>
              </Box>

              <Paper variant="outlined" sx={{ maxHeight: 280, overflow: 'auto' }}>
                <List dense>
                  {batchState.documents.map((doc) => {
                    const fileState = filesByDocId[doc.document_id];
                    const isFileLoading = !fileState || fileState.status === 'loading';
                    const fileError = fileState?.status === 'error' ? fileState.error : null;
                    const readyFiles = fileState?.status === 'ready' ? fileState.readyFiles : [];
                    const selectedIds = selectedFileIdsByDocId[doc.document_id] ?? [];
                    const skipWarning = fileState?.status === 'ready'
                      ? getSetupSkipWarning(
                        readyFiles,
                        selectedIds,
                        clearedBySupplementsOnlyDocIds.has(doc.document_id),
                      )
                      : null;

                    return (
                      <ListItem
                        key={doc.id}
                        alignItems="flex-start"
                        secondaryAction={
                          <IconButton
                            edge="end"
                            size="small"
                            onClick={(e) => handleDocumentMenuOpen(e, doc)}
                            aria-label="document actions"
                          >
                            <MoreVertIcon fontSize="small" />
                          </IconButton>
                        }
                      >
                        <ListItemIcon sx={{ minWidth: 32, mt: 0.5 }}>
                          <DocumentIcon fontSize="small" />
                        </ListItemIcon>
                        <ListItemText
                          primary={doc.title}
                          secondary={
                            <Box sx={{ mt: 0.5 }}>
                              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap', maxWidth: '100%' }}>
                                <Typography variant="caption" color="text.secondary">
                                  Reading:
                                </Typography>
                                {isFileLoading ? (
                                  <Typography variant="caption" color="text.secondary">
                                    Loading files…
                                  </Typography>
                                ) : fileError ? (
                                  <Box
                                    role="alert"
                                    sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}
                                  >
                                    <Typography variant="caption" color="error">
                                      {fileError}
                                    </Typography>
                                    <Button
                                      type="button"
                                      size="small"
                                      variant="text"
                                      disabled={isStartingBatch}
                                      onClick={() => void loadDocumentFiles(doc.document_id)}
                                      sx={{ minWidth: 0, p: 0, textTransform: 'none', fontSize: '0.75rem' }}
                                    >
                                      Retry
                                    </Button>
                                  </Box>
                                ) : (
                                  <FileReadingMenu
                                    files={readyFiles}
                                    selectedFileIds={selectedIds}
                                    onChange={(nextIds) => handleDocumentReadingChange(doc.document_id, nextIds)}
                                    disabled={isStartingBatch}
                                    ariaLabel="Reading"
                                    size="small"
                                  />
                                )}
                              </Box>
                              {skipWarning && (
                                <Typography
                                  variant="caption"
                                  color="text.secondary"
                                  sx={{ display: 'block', mt: 0.5 }}
                                >
                                  {skipWarning}
                                </Typography>
                              )}
                            </Box>
                          }
                          sx={{ pr: 3, my: 0.25 }}
                          slotProps={{
                            primary: { noWrap: true },
                            secondary: { component: 'div' },
                          }}
                        />
                      </ListItem>
                    );
                  })}
                </List>
              </Paper>
            </>
          )}
        </Box>

        <Divider sx={{ my: 2 }} />

        {/* Flow Selection */}
        <Box sx={{ mb: 3, flexShrink: 0 }}>
          <Typography variant="subtitle2" gutterBottom sx={{
            color: "text.secondary"
          }}>
            Flow
          </Typography>
          <FormControl fullWidth size="small">
            <InputLabel>Select a flow</InputLabel>
            <Select
              value={batchState.selectedFlowId || ''}
              label="Select a flow"
              onChange={(e) => handleFlowChange(e.target.value)}
              disabled={loadingFlows || batchState.documents.length === 0 || isStartingBatch}
            >
              {flows.map((flow) => (
                <MenuItem key={flow.id} value={flow.id}>
                  {flow.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          {flowLoadError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {flowLoadError}
            </Alert>
          )}

          {/* Flow Validation Status */}
          {batchState.flowValidation && (
            <Box sx={{ mt: 1 }}>
              {batchState.flowValidation.valid ? (
                <Alert severity="success" sx={{ py: 0.5 }}>
                  Valid: PDF input, file output
                </Alert>
              ) : (
                <Alert severity="error" sx={{ py: 0.5 }}>
                  {batchState.flowValidation.errors.map((err, i) => (
                    <div key={i}>{err}</div>
                  ))}
                </Alert>
              )}
            </Box>
          )}
        </Box>

        {/* Recent Batches Section */}
        {recentBatches.length > 0 && (
          <>
            <Divider sx={{ my: 2 }} />
            <Box sx={{ mb: 2, flexShrink: 0 }}>
              <Typography variant="subtitle2" gutterBottom sx={{
                color: "text.secondary"
              }}>
                Recent Batches
              </Typography>
              <Paper variant="outlined" sx={{ maxHeight: 180, overflow: 'auto' }}>
                <List dense>
                  {recentBatches.map((batch) => (
                    <ListItem
                      key={batch.id}
                      aria-disabled={isStartingBatch || undefined}
                      onClick={() => {
                        if (!isStartingBatch) {
                          void handleViewRecentBatch(batch.id);
                        }
                      }}
                      sx={{
                        cursor: isStartingBatch ? 'default' : 'pointer',
                        opacity: isStartingBatch ? 0.6 : 1,
                        '&:hover': isStartingBatch ? undefined : { bgcolor: 'action.hover' },
                      }}
                    >
                      <ListItemText
                        primary={
                          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                            <Typography variant="body2" noWrap sx={{ flexGrow: 1 }}>
                              {batch.flow_name || `Batch ${batch.id.slice(0, 8)}`}
                            </Typography>
                            <Chip
                              label={batch.status}
                              size="small"
                              color={getBatchStatusColor(batch.status)}
                              sx={{ height: 20, fontSize: '0.7rem' }}
                            />
                          </Box>
                        }
                        secondary={
                          <Typography variant="caption" sx={{
                            color: "text.secondary"
                          }}>
                            {batch.completed_documents}/{batch.total_documents} docs
                            {batch.skipped_documents > 0 ? ` • ${batch.skipped_documents} skipped` : ''} •{' '}
                            {new Date(batch.created_at).toLocaleDateString()}
                          </Typography>
                        }
                      />
                    </ListItem>
                  ))}
                </List>
              </Paper>
            </Box>
          </>
        )}

        <Box sx={{ flexGrow: 1 }} />

        {anyFilesError && (
          <Alert severity="error" sx={{ mb: 1.5, py: 0.5, flexShrink: 0 }}>
            Could not load files for one or more selected papers. Retry before starting.
          </Alert>
        )}

        {/* Run count + Start Button */}
        <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1.5, flexWrap: 'wrap', flexShrink: 0 }}>
          {batchState.documents.length > 0 && (
            <Typography variant="body2" color="text.secondary" sx={{ fontWeight: 500 }}>
              {anyFilesLoading
                ? 'Loading files…'
                : anyFilesError
                  ? 'File list unavailable'
                  : formatRunCountSummary(runnableDocumentCount, batchState.documents.length)}
            </Typography>
          )}
          <Button
            variant="contained"
            size="large"
            startIcon={<StartIcon />}
            onClick={handleStartBatch}
            disabled={startDisabled}
            sx={{ flexGrow: batchState.documents.length === 0 ? 1 : 0, ml: 'auto' }}
          >
            Start Batch
          </Button>
        </Box>
      </Paper>
    );
  };

  // Render running panel (left side during processing)
  const renderRunningPanel = () => (
    <Paper sx={{ p: 3, height: '100%', display: 'flex', flexDirection: 'column' }}>
      <Typography variant="h6" gutterBottom>
        Progress
      </Typography>

      {/* Progress Bar */}
      <Box sx={{ mb: 3 }}>
        <Box sx={{ display: 'flex', justifyContent: 'space-between', mb: 1 }}>
          <Typography variant="body2">
            {processedCount} / {batchState.totalCount}
          </Typography>
          <Typography variant="body2">{Math.round(progressPercent)}%</Typography>
        </Box>
        <LinearProgress variant="determinate" value={progressPercent} />
      </Box>

      {/* Document Status List */}
      <Paper variant="outlined" sx={{ flexGrow: 1, overflow: 'auto', mb: 2 }}>
        <List dense>
          {batchState.documents.map((doc) => (
            <ListItem
              key={doc.id}
              alignItems="flex-start"
              secondaryAction={
                <Box sx={{ display: 'flex', gap: 0.5 }}>
                  {doc.status === 'completed' && activeBatchId && (
                    <AuthoritativeReviewAndCurateButton
                      authoritativeReviewSessionIds={doc.review_session_ids}
                      disabledReason="No prepared review sessions are available for this completed document."
                      documentId={doc.document_id}
                      flowRunId={doc.flow_run_id}
                      originSessionId={doc.origin_session_id}
                      adapterKeys={doc.adapter_keys}
                      iconOnly={true}
                      size="small"
                    />
                  )}
                  <IconButton
                    edge="end"
                    size="small"
                    onClick={(e) => handleDocumentMenuOpen(e, doc)}
                    aria-label="document actions"
                  >
                    <MoreVertIcon fontSize="small" />
                  </IconButton>
                </Box>
              }
            >
              <ListItemIcon sx={{ minWidth: 36, mt: 0.5 }}>
                {getStatusIcon(doc.status)}
              </ListItemIcon>
              <ListItemText
                primary={doc.title}
                secondary={
                  <>
                    {doc.status === 'skipped'
                      ? renderSkippedRowSecondary(doc)
                      : (
                        doc.status === 'processing' ? 'Processing...' :
                        doc.status === 'completed' ? `${doc.processing_time_ms}ms` :
                        doc.status === 'failed' ? doc.error_message :
                        reviewOutcomeLabel(doc.status) || 'Pending'
                      )}
                    {renderFilesReadRowSection(doc)}
                  </>
                }
                sx={{ pr: 2 }}
                slotProps={{
                  primary: { noWrap: true },
                  secondary: { component: 'div' },
                }}
              />
            </ListItem>
          ))}
        </List>
      </Paper>

      {/* Cancel Button */}
      <Button
        variant="outlined"
        color="error"
        startIcon={<CancelIcon />}
        onClick={handleCancelBatch}
        fullWidth
      >
        Cancel Batch
      </Button>
    </Paper>
  );

  // Render completed panel (left side when done)
  const renderCompletedPanel = () => (
    <Paper sx={{ p: 3, height: '100%', display: 'flex', flexDirection: 'column' }}>
      <Typography variant="h6" gutterBottom>
        Batch Complete
      </Typography>

      {/* Summary */}
      <Box sx={{ mb: 2 }}>
        <Typography variant="body2" sx={{
          color: "text.secondary"
        }}>
          Flow: {flows.find(f => f.id === batchState.selectedFlowId)?.name || 'Unknown'}
        </Typography>
        <Box sx={{ display: 'flex', gap: 1, mt: 1, flexWrap: 'wrap' }}>
          <Chip
            icon={<SuccessIcon />}
            label={`${batchState.completedCount} successful`}
            color="success"
            size="small"
          />
          {setAsideTotal > 0 && (
            <Chip
              size="small"
              variant="outlined"
              color={setAsideAnyLeftOut ? 'warning' : 'default'}
              icon={<InfoOutlinedIcon />}
              label={setAsideChipLabel}
              onClick={() => openSetAsideViewer(setAsideDocuments)}
            />
          )}
          {batchState.reviewPendingCount > 0 && <Chip size="small" color="warning" label={`${batchState.reviewPendingCount} awaiting review`} />}
          {batchState.reviewExhaustedCount > 0 && <Chip size="small" color="warning" label={`${batchState.reviewExhaustedCount} review limits reached`} />}
          {batchState.interruptedCount > 0 && <Chip size="small" color="warning" label={`${batchState.interruptedCount} interrupted`} />}
          {batchState.skippedCount > 0 && (
            <Chip
              icon={<SkippedIcon />}
              label={`${batchState.skippedCount} skipped`}
              variant="outlined"
              size="small"
            />
          )}
          {batchState.failedCount > 0 && (
            <Chip
              icon={<ErrorIcon />}
              label={`${batchState.failedCount} failed`}
              color="error"
              size="small"
            />
          )}
        </Box>
      </Box>

      {setAsideDocuments.length > 1 && (
        <Box
          sx={{
            mb: 2,
            p: 1.5,
            border: 1,
            borderRadius: 1,
            borderColor: setAsideAnyLeftOut ? 'warning.main' : 'divider',
          }}
        >
          <Typography variant="body2">
            <Box component="span" sx={{ fontWeight: 700 }}>
              {recordCountText(setAsideTotal)} set aside in {setAsideDocuments.length} papers.
            </Box>
            {setAsideSummarySentence && ` ${setAsideSummarySentence}`}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            color={setAsideAnyLeftOut ? 'warning' : 'primary'}
            onClick={() => openSetAsideViewer(setAsideDocuments)}
            sx={{ mt: 1, textTransform: 'none' }}
          >
            View all set-aside records
          </Button>
        </Box>
      )}

      {/* Results List */}
      <Typography variant="subtitle2" gutterBottom sx={{
        color: "text.secondary"
      }}>
        Results
      </Typography>
      <Paper variant="outlined" sx={{ flexGrow: 1, overflow: 'auto', mb: 2 }}>
        <List dense>
          {batchState.documents.map((doc) => (
            <ListItem
              key={doc.id}
              alignItems="flex-start"
              secondaryAction={
                <Box sx={{ display: 'flex', gap: 0.5 }}>
                  {doc.status === 'completed' && activeBatchId && (
                    <AuthoritativeReviewAndCurateButton
                      authoritativeReviewSessionIds={doc.review_session_ids}
                      disabledReason="No prepared review sessions are available for this completed document."
                      documentId={doc.document_id}
                      flowRunId={doc.flow_run_id}
                      originSessionId={doc.origin_session_id}
                      adapterKeys={doc.adapter_keys}
                      iconOnly={true}
                      size="small"
                    />
                  )}
                  <IconButton
                    size="small"
                    onClick={(e) => handleDocumentMenuOpen(e, doc)}
                    aria-label="document actions"
                  >
                    <MoreVertIcon fontSize="small" />
                  </IconButton>
                  {doc.status === 'completed' && doc.result_files.map((resultFile) => (
                    <Tooltip
                      key={resultFile.file_id}
                      title={`Download ${resultFile.filename}${resultFile.formatter_label ? ` (${resultFile.formatter_label}${resultFile.source_label ? ` from ${resultFile.source_label}` : ''})` : ''}`}
                    >
                      <IconButton
                        edge="end"
                        size="small"
                        aria-label={`Download ${resultFile.filename}`}
                        onClick={() => handleDownloadFile(resultFile)}
                      >
                        <DownloadIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  ))}
                </Box>
              }
            >
              <ListItemIcon sx={{ minWidth: 36, mt: 0.5 }}>
                {getStatusIcon(doc.status)}
              </ListItemIcon>
              <ListItemText
                primary={doc.title}
                secondary={
                  <>
                    {doc.status === 'skipped'
                      ? renderSkippedRowSecondary(doc)
                      : (
                        reviewOutcomeLabel(doc.status) || (doc.status === 'failed'
                          ? doc.error_message
                          : doc.result_files.length
                            ? `${doc.output_status === 'partial' ? 'Partial output · ' : ''}${doc.result_files
                              .map((resultFile) => `${resultFile.filename}${resultFile.formatter_label ? ` (${resultFile.formatter_label}${resultFile.source_label ? ` from ${resultFile.source_label}` : ''})` : ''}`)
                              .join(' · ')}${getMissingOutputSummary(doc) ? ` · Missing: ${getMissingOutputSummary(doc)}` : ''}${getEmptyOutputSummary(doc) ? ` · ${getEmptyOutputSummary(doc)}` : ''}`
                            : getEmptyOutputSummary(doc) || undefined)
                      )}
                    {renderFilesReadRowSection(doc)}
                    {doc.status === 'completed' && doc.set_aside && renderSetAsideRowNotice(doc, doc.set_aside)}
                  </>
                }
                sx={{ pr: 2 }}
                slotProps={{
                  primary: { noWrap: true },
                  secondary: { component: 'div' },
                }}
              />
            </ListItem>
          ))}
        </List>
      </Paper>

      {/* Action Buttons */}
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
        <Button
          variant="contained"
          startIcon={<DownloadIcon />}
          disabled={!batchState.documents.some(doc => doc.status === 'completed' && doc.result_files.length > 0)}
          onClick={handleDownloadZip}
          fullWidth
        >
          Download ZIP
        </Button>
        <Button
          variant="outlined"
          startIcon={<AddIcon />}
          onClick={() => {
            invalidatePendingRecentBatchRequest();
            setActiveBatchId(null);
            setExpandedReadDocIds({});
            setFilesByDocId({});
            setSelectedFileIdsByDocId({});
            setClearedBySupplementsOnlyDocIds(new Set());
            replaceAuditEvents([]);
            setBatchState(prev => ({
              ...prev,
              status: 'setup',
              documents: [],
              selectedFlowId: null,
              flowValidation: null,
              completedCount: 0,
              failedCount: 0,
              skippedCount: 0,
              reviewPendingCount: 0, reviewExhaustedCount: 0, interruptedCount: 0,
              totalCount: 0,
            }));
          }}
          fullWidth
        >
          Start New Batch
        </Button>
      </Box>
    </Paper>
  );

  // Render appropriate left panel based on status
  const renderLeftPanel = () => {
    switch (batchState.status) {
      case 'running':
        return renderRunningPanel();
      case 'completed':
      case 'cancelled':
        return renderCompletedPanel();
      default:
        return renderSetupPanel();
    }
  };

  return (
    <Box sx={{ display: 'flex', justifyContent: 'center', width: '100%', height: '100%', p: 2 }}>
      <Box sx={{ display: 'flex', gap: 2, width: '100%', maxWidth: 1200, minHeight: 0 }}>
        {/* Left Panel - Setup/Progress/Results */}
        <Box sx={{ width: 400, flexShrink: 0, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
          {renderLeftPanel()}
        </Box>

        {/* Right Panel - Audit Log */}
        <Box sx={{ flexGrow: 1, minWidth: 0 }}>
          <Paper sx={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
            <Box sx={{ p: 2, borderBottom: 1, borderColor: 'divider' }}>
              <Typography variant="h6">Audit Log</Typography>
            </Box>
            <Box sx={{ flexGrow: 1, minHeight: 0 }}>
              {/* CR-1: Use correct AuditPanel props interface */}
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
                isStreaming={batchState.status === 'running'}
              />
            </Box>
          </Paper>
        </Box>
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
          <RateReviewIcon fontSize="small" sx={{ mr: 1 }} />
          Provide Feedback
        </MenuItem>
        <Divider />
        <MenuItem onClick={handleCopyTraceId}>
          <ContentCopyIcon fontSize="small" sx={{ mr: 1 }} />
          Copy Trace ID
        </MenuItem>
      </Menu>

      {/* Read-only viewer of records the review set aside */}
      <SetAsideRecordsDialog
        open={setAsideViewer.open && setAsidePapers.length > 0}
        onClose={() => setSetAsideViewer((current) => ({ ...current, open: false }))}
        flowName={flows.find(f => f.id === batchState.selectedFlowId)?.name || 'Unknown'}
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
