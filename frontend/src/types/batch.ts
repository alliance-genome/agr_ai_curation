/** Batch processing API and SSE contract types. */

import type { PendingSupplement } from '@/components/pdfViewer/viewerFiles';

export type BatchLifecycleStatus = 'pending' | 'running' | 'completed' | 'cancelled';

export type BatchDocumentStatus =
  | 'pending'
  | 'processing'
  | 'completed'
  | 'failed'
  | 'skipped'
  | 'review_pending'
  | 'review_exhausted'
  | 'interrupted';

export interface BatchDocumentInput {
  document_id: string;
  selected_file_ids: string[];
}

export interface BatchCreateRequest {
  flow_id: string;
  documents: BatchDocumentInput[];
  send_to_curation?: boolean;
}

export interface BatchValidationResponse {
  valid: boolean;
  errors: string[];
  error_codes?: string[];
  has_file_output?: boolean;
  has_curation_handoff?: boolean;
}

export interface BatchCurationSessionsRequest {
  document_ids?: string[];
}

export interface BatchDocumentCurationSessionResult {
  batch_document_id: string;
  document_id: string;
  status: 'created' | 'reused' | 'skipped' | 'failed';
  review_session_ids: string[];
  adapter_keys: string[];
  reason?: string | null;
  error_code?: string | null;
}

export interface BatchCurationSessionsResponse {
  batch_id: string;
  flow_run_id: string;
  prepared_session_ids: string[];
  created_count: number;
  reused_count: number;
  skipped_count: number;
  failed_count: number;
  documents: BatchDocumentCurationSessionResult[];
}

export interface BatchFileRead {
  file_id: string;
  file_name: string;
  role?: string | null;
  converted_artifact_id?: string | null;
  converted_artifact_sha256?: string | null;
  removed?: boolean | null;
}

export interface BatchDocumentProvenance {
  status: BatchDocumentStatus;
  selected_file_ids?: string[] | null;
  files_read?: BatchFileRead[] | null;
  skip_reason?: string | null;
}

export interface BatchResultFile {
  file_id: string;
  filename: string;
  download_url: string;
  format?: string;
  formatter_node_id?: string;
  source_node_id?: string;
  formatter_label?: string;
  source_label?: string;
  source_extraction_result_ids?: string[];
  source_keys?: string[];
  source_envelope_ids?: string[];
}

export interface BatchOutputBranch {
  source_node_id: string;
  output_node_id: string;
  formatter_label?: string;
  source_label?: string;
  status: 'completed' | 'missing';
  failure_reason?: string;
  output?: {
    type?: string;
    extraction_outcome?: string;
    formatter_node_id?: string;
  } | null;
}

export interface BatchDocumentResponse {
  id: string;
  document_id: string;
  document_title?: string | null;
  position: number;
  status: BatchDocumentStatus;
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
  trace_id?: string;
  adapter_keys?: string[];
  extraction_result_ids?: string[];
  extraction_result_refs?: Array<Record<string, unknown>>;
  flow_run_id?: string;
  origin_session_id?: string;
  review_session_ids?: string[] | null;
  review_details?: Record<string, unknown> | null;
}

/** Column-only batch discovery contract. Detail remains an on-demand request. */
export interface BatchSummary {
  id: string;
  flow_id: string;
  flow_name: string | null;
  status: BatchLifecycleStatus;
  total_documents: number;
  completed_documents: number;
  failed_documents: number;
  skipped_documents: number;
  review_pending_documents: number;
  review_exhausted_documents: number;
  interrupted_documents: number;
  send_to_curation?: boolean;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
}

export interface BatchResponse extends BatchSummary {
  documents: BatchDocumentResponse[];
}

export interface BatchListResponse {
  batches: BatchSummary[];
  total: number;
  next_cursor: string | null;
}

export interface BatchTerminalResponse {
  batches: BatchSummary[];
  window_start: string;
  window_end: string;
  next_cursor: string | null;
  coverage: 'recent_window' | 'reset';
}

export interface BatchLookupResponse {
  batches: BatchSummary[];
  unavailable_ids: string[];
}
