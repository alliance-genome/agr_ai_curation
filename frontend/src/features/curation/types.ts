import type { AgentExecutionReceipt } from '../../types/agentExecution'
import type { EntityTag } from './entityTags/types'
import type { PendingSupplement, ViewerFile } from '@/components/pdfViewer/viewerFiles'

export {
  DOMAIN_ENVELOPE_VALIDATION_STATUSES,
  EVIDENCE_ANCHOR_KINDS,
  EVIDENCE_LOCATOR_QUALITIES,
  EVIDENCE_SUPPORTS_DECISIONS,
  FIELD_VALIDATION_STATUSES,
  SUBMISSION_MODES,
} from './contracts'

export type {
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeProjectionRef,
  DomainEnvelopeReviewCuratorOverride,
  DomainEnvelopeReviewFieldResolution,
  DomainEnvelopeReviewResolvedValue,
  DomainEnvelopeReviewRow,
  DomainEnvelopeReviewRowsResponse,
  DomainEnvelopeReviewRowSummaryField,
  DomainEnvelopeValidationFindingProjection,
  DomainEnvelopeValidationStatus,
  DomainEnvelopeValidationSummaryProjection,
  EvidenceAnchor,
  EvidenceAnchorKind,
  EvidenceLocatorQuality,
  EvidenceSupportsDecision,
  FieldValidationResult,
  FieldValidationStatus,
  ResolutionState,
  SubmissionDomainAdapter,
  SubmissionMode,
  SubmissionPayloadContract,
  SubmissionPayloadJson,
  SubmissionTargetKey,
  ValidationCandidateMatch,
  ValidationCandidateScientificAssessment,
} from './contracts'

import type {
  DomainEnvelopeReviewRowsResponse,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeProjectionRef,
  DomainEnvelopeValidationSummaryProjection,
  EvidenceAnchor,
  FieldValidationResult,
  SubmissionMode,
  SubmissionPayloadContract,
  SubmissionTargetKey,
} from './contracts'

export const CURATION_SESSION_STATUSES = [
  'new',
  'in_progress',
  'paused',
  'ready_for_submission',
  'submitted',
  'rejected',
] as const

export type CurationSessionStatus = (typeof CURATION_SESSION_STATUSES)[number]

export const CURATION_CANDIDATE_STATUSES = [
  'pending',
  'accepted',
  'rejected',
] as const

export type CurationCandidateStatus = (typeof CURATION_CANDIDATE_STATUSES)[number]

export const CURATION_CANDIDATE_SOURCES = [
  'extracted',
  'manual',
  'imported',
] as const

export type CurationCandidateSource = (typeof CURATION_CANDIDATE_SOURCES)[number]

export const CURATION_CANDIDATE_ACTIONS = [
  'accept',
  'reject',
  'reset',
] as const

export type CurationCandidateAction = (typeof CURATION_CANDIDATE_ACTIONS)[number]

export const CURATION_ENVELOPE_FIELD_PATCH_OPERATIONS = [
  'replace',
  // One atomic curator override of a resolvable value's identity keys (ALL-1283).
  'replace_identity',
  // Remove one element of a list of resolvable values (before = the stored element).
  'remove',
] as const

export type CurationEnvelopeFieldPatchOperation =
  (typeof CURATION_ENVELOPE_FIELD_PATCH_OPERATIONS)[number]

export const CURATION_VALIDATION_SNAPSHOT_STATES = [
  'not_requested',
  'pending',
  'completed',
  'failed',
  'stale',
] as const

export type CurationValidationSnapshotState =
  (typeof CURATION_VALIDATION_SNAPSHOT_STATES)[number]

export const CURATION_VALIDATION_SCOPES = [
  'candidate',
  'session',
] as const

export type CurationValidationScope = (typeof CURATION_VALIDATION_SCOPES)[number]

export const CURATION_ACTION_TYPES = [
  'session_created',
  'session_status_updated',
  // Nothing writes this since sessions became private to their creator
  // (ALL-1547); it stays so action-log entries written before then still load.
  'session_assigned',
  'candidate_created',
  'candidate_deleted',
  'candidate_updated',
  'envelope_field_patched',
  'curator_validation_override',
  'candidate_accepted',
  'candidate_rejected',
  'candidate_reset',
  'validation_requested',
  'validation_completed',
  'evidence_recomputed',
  'evidence_manual_added',
  'submission_previewed',
  'submission_executed',
  'submission_retried',
  'document_reference_linked',
  'document_reference_unlinked',
] as const

export type CurationActionType = (typeof CURATION_ACTION_TYPES)[number]

export const CURATION_ACTOR_TYPES = [
  'user',
  'system',
  'adapter',
] as const

export type CurationActorType = (typeof CURATION_ACTOR_TYPES)[number]

export const CURATION_EVIDENCE_SOURCES = [
  'extracted',
  'manual',
  'recomputed',
] as const

export type CurationEvidenceSource = (typeof CURATION_EVIDENCE_SOURCES)[number]

export const CURATION_SESSION_SORT_FIELDS = [
  'prepared_at',
  'last_worked_at',
  'status',
  'document_title',
  'adapter',
  'candidate_count',
  'validation',
  'evidence',
] as const

export type CurationSessionSortField = (typeof CURATION_SESSION_SORT_FIELDS)[number]

export const CURATION_SORT_DIRECTIONS = [
  'asc',
  'desc',
] as const

export type CurationSortDirection = (typeof CURATION_SORT_DIRECTIONS)[number]

export const CURATION_QUEUE_NAVIGATION_DIRECTIONS = [
  'next',
  'previous',
] as const

export type CurationQueueNavigationDirection =
  (typeof CURATION_QUEUE_NAVIGATION_DIRECTIONS)[number]

export const CURATION_SUBMISSION_STATUSES = [
  'preview_ready',
  'export_ready',
  'pending',
  'queued',
  'accepted',
  'validation_errors',
  'conflict',
  'manual_review_required',
  'failed',
] as const

export type CurationSubmissionStatus = (typeof CURATION_SUBMISSION_STATUSES)[number]

export const CURATION_EXTRACTION_SOURCE_KINDS = [
  'chat',
  'flow',
  'manual_import',
] as const

export type CurationExtractionSourceKind =
  (typeof CURATION_EXTRACTION_SOURCE_KINDS)[number]

export type CurationStructuredPayload = Record<string, unknown> | Array<unknown>

export interface CurationActorRef {
  actor_id?: string | null
  display_name?: string | null
  email?: string | null
}

export interface CurationAdapterRef {
  adapter_key: string
  display_label?: string | null
  color_token?: string | null
  direct_submit_supported?: boolean
  metadata: Record<string, unknown>
}

export interface CurationDocumentRef {
  document_id: string
  title: string
  filename?: string | null
  pmid?: string | null
  doi?: string | null
  citation_label?: string | null
  pdf_url?: string | null
  viewer_url?: string | null
  page_count?: number | null
  publication_year?: number | null
  reference_curie?: string | null
  reference_source?: CurationDocumentReferenceSource | null
}

/** The session's document with the paper's files, in tab order (inventory and workspace viewer). */
export interface CurationSessionDocumentRef extends CurationDocumentRef {
  files: ViewerFile[]
  reference_title?: string | null
  provider_supplement_count?: number | null
  pending_supplements?: PendingSupplement[]
}

export type CurationDocumentReferenceSource = 'imported' | 'curator_link'

export type CurationDocumentReferenceStatus =
  | 'found'
  | 'linked'
  | 'unlinked'
  | 'invalid_identifier'
  | 'not_found'
  | 'access_denied'
  | 'token_unavailable'
  | 'source_unavailable'

export interface CurationDocumentReferenceResult {
  status: CurationDocumentReferenceStatus
  message: string
  reference_curie?: string | null
  reference_title?: string | null
  provider?: string | null
  external_ids?: Record<string, string | string[]> | null
}

export interface CurationDateRange {
  from_at?: string | null
  to_at?: string | null
}

export interface CurationEvidenceQualityCounts {
  exact_quote: number
  normalized_quote: number
  section_only: number
  page_only: number
  document_only: number
  unresolved: number
}

export interface CurationEvidenceSummary {
  total_anchor_count: number
  resolved_anchor_count: number
  viewer_highlightable_anchor_count: number
  quality_counts: CurationEvidenceQualityCounts
  degraded: boolean
  warnings: string[]
}

export interface CurationValidationCounts {
  validated: number
  ambiguous: number
  not_found: number
  invalid_format: number
  conflict: number
  unresolved: number
  skipped: number
  overridden: number
}

export interface CurationValidationSummary {
  state: CurationValidationSnapshotState
  counts: CurationValidationCounts
  last_validated_at?: string | null
  stale_field_keys: string[]
  warnings: string[]
}

export interface CurationSessionProgress {
  total_candidates: number
  reviewed_candidates: number
  pending_candidates: number
  accepted_candidates: number
  rejected_candidates: number
  manual_candidates: number
  hidden_candidates?: number
}

export interface CurationCandidateSubmissionReadiness {
  candidate_id: string
  ready: boolean
  blocking_reasons: string[]
  warnings: string[]
  blockers: CurationSubmissionReadinessBlocker[]
}

export interface CurationSubmissionReadinessBlockerDetails {
  [key: string]: unknown
  curator_override?: {
    allowed?: boolean
  }
  required?: boolean
  blocking?: boolean
  finding_id?: string
}

export interface CurationSubmissionReadinessBlocker {
  envelope_id: string
  object_id?: string | null
  field_path?: string | null
  severity: string
  status: string
  code?: string | null
  message: string
  provider_refs: Record<string, unknown>
  projection_ref: Record<string, unknown>
  details: CurationSubmissionReadinessBlockerDetails
}

export interface CurationDraftField {
  field_key: string
  label: string
  value?: unknown | null
  seed_value?: unknown | null
  field_type?: string | null
  group_key?: string | null
  group_label?: string | null
  order: number
  required: boolean
  read_only: boolean
  dirty: boolean
  stale_validation: boolean
  evidence_anchor_ids: string[]
  validation_result?: FieldValidationResult | null
  metadata: Record<string, unknown>
}

export interface CurationDraft {
  draft_id: string
  candidate_id: string
  adapter_key: string
  version: number
  title?: string | null
  summary?: string | null
  fields: CurationDraftField[]
  notes?: string | null
  created_at: string
  updated_at: string
  last_saved_at?: string | null
  metadata: Record<string, unknown>
}

export interface EvidenceSourceFragment {
  span_id?: string | null
  file_id?: string
  file_name?: string
  chunk_id?: string | null
  document_id?: string | null
  text?: string | null
  char_start?: number | null
  char_end?: number | null
  text_hash?: string | null
  page?: number | null
  section?: string | null
  subsection?: string | null
  figure_reference?: string | null
  span_index?: number | null
  span_type?: string | null
  spanizer_version?: string | null
  /** Served for table-row fragments only: the row's cell text, for searching a PDF. Never stored. */
  search_text?: string | null
  anchor?: Record<string, unknown> | null
  bbox?: Record<string, unknown> | null
  bounding_boxes?: Record<string, unknown>[] | null
}

export interface EvidenceRecord {
  historical_page_suppressed?: true
  entity: string
  verified_quote: string
  /** Null when the file has no pages to cite (text files, PDF supplements without page data). */
  page: number | null
  /** Null only when the record names its file (text before the file's first heading). */
  section: string | null
  subsection?: string
  chunk_id: string
  chunk_ids?: string[]
  document_id?: string
  source_span_ids?: string[]
  source_fragments?: EvidenceSourceFragment[]
  figure_reference?: string
  /**
   * The file of the paper the quote is in. Every record written from 0.12.0 has it;
   * a record without it was saved before files were recorded.
   */
  file_id?: string
  file_name?: string
}

export interface CurationEvidenceRecord {
  anchor_id: string
  candidate_id: string
  source: CurationEvidenceSource
  field_keys: string[]
  field_group_keys: string[]
  is_primary: boolean
  anchor: EvidenceAnchor
  /** The file the anchor is in (beside the anchor); absent on evidence saved before files were recorded. */
  file_id?: string
  created_at: string
  updated_at: string
  warnings: string[]
}

export interface CurationValidationSnapshot {
  snapshot_id: string
  scope: CurationValidationScope
  session_id: string
  candidate_id?: string | null
  adapter_key?: string | null
  state: CurationValidationSnapshotState
  field_results: Record<string, FieldValidationResult>
  summary: CurationValidationSummary
  requested_at?: string | null
  completed_at?: string | null
  warnings: string[]
}

export interface CurationCandidate {
  candidate_id: string
  session_id: string
  source: CurationCandidateSource
  status: CurationCandidateStatus
  order: number
  adapter_key: string
  display_label?: string | null
  secondary_label?: string | null
  conversation_summary?: string | null
  extraction_result_id?: string | null
  execution_receipt?: AgentExecutionReceipt | null
  projection_ref?: DomainEnvelopeProjectionRef | null
  draft: CurationDraft
  evidence_anchors: CurationEvidenceRecord[]
  evidence_anchor_projections?: DomainEnvelopeEvidenceAnchorProjection[]
  validation?: CurationValidationSummary | null
  has_active_validators?: boolean
  validation_summary_projections?: DomainEnvelopeValidationSummaryProjection[]
  evidence_summary?: CurationEvidenceSummary | null
  created_at: string
  updated_at: string
  last_reviewed_at?: string | null
  metadata: Record<string, unknown>
}

export interface CurationActionLogEntry {
  action_id: string
  session_id: string
  candidate_id?: string | null
  draft_id?: string | null
  action_type: CurationActionType
  actor_type: CurationActorType
  actor?: CurationActorRef | null
  occurred_at: string
  previous_session_status?: CurationSessionStatus | null
  new_session_status?: CurationSessionStatus | null
  previous_candidate_status?: CurationCandidateStatus | null
  new_candidate_status?: CurationCandidateStatus | null
  changed_field_keys: string[]
  evidence_anchor_ids: string[]
  reason?: string | null
  message?: string | null
  metadata: Record<string, unknown>
}

export interface CurationSessionFilters {
  statuses?: CurationSessionStatus[]
  adapter_keys?: string[]
  tags?: string[]
  flow_run_id?: string | null
  origin_session_id?: string | null
  document_id?: string | null
  search?: string | null
  prepared_between?: CurationDateRange | null
  last_worked_between?: CurationDateRange | null
  saved_view_id?: string | null
}

export interface CurationSavedView {
  view_id: string
  name: string
  description?: string | null
  filters: CurationSessionFilters
  sort_by: CurationSessionSortField
  sort_direction: CurationSortDirection
  is_default: boolean
  created_by?: CurationActorRef | null
  created_at: string
  updated_at: string
}

export interface CurationPageInfo {
  page: number
  page_size: number
  total_items: number
  total_pages: number
  has_next_page: boolean
  has_previous_page: boolean
}

export interface CurationFlowRunSummary {
  flow_run_id: string
  display_label?: string | null
  session_count: number
  reviewed_count: number
  pending_count: number
  submitted_count: number
  last_activity_at?: string | null
}

export interface CurationQueueContext {
  filters: CurationSessionFilters
  sort_by: CurationSessionSortField
  sort_direction: CurationSortDirection
  position?: number | null
  total_sessions?: number | null
  previous_session_id?: string | null
  next_session_id?: string | null
}

export interface CurationSubmissionRecord {
  submission_id: string
  session_id: string
  adapter_key: string
  mode: SubmissionMode
  target_key: SubmissionTargetKey
  status: CurationSubmissionStatus
  idempotency_key?: string | null
  attempt_state?: 'pending' | 'sending' | 'succeeded' | 'failed' | 'unknown' | null
  attempt_state_history?: Record<string, unknown>[]
  retention_expires_at?: string | null
  readiness: CurationCandidateSubmissionReadiness[]
  payload?: SubmissionPayloadContract | null
  requested_at: string
  completed_at?: string | null
  external_reference?: string | null
  response_message?: string | null
  validation_errors: string[]
  warnings: string[]
  submission_state: Record<string, unknown>
  target_result_history: Record<string, unknown>[]
}

export interface CurationExtractionResultRecord {
  extraction_result_id: string
  execution_receipt?: AgentExecutionReceipt | null
  document_id: string
  adapter_key?: string | null
  agent_key: string
  source_kind: CurationExtractionSourceKind
  origin_session_id?: string | null
  trace_id?: string | null
  flow_run_id?: string | null
  user_id?: string | null
  candidate_count: number
  conversation_summary?: string | null
  payload_json: CurationStructuredPayload
  created_at: string
  metadata: Record<string, unknown>
}

export interface CurationSessionSummary {
  session_id: string
  status: CurationSessionStatus
  adapter: CurationAdapterRef
  document: CurationSessionDocumentRef
  flow_run_id?: string | null
  progress: CurationSessionProgress
  validation?: CurationValidationSummary | null
  evidence?: CurationEvidenceSummary | null
  current_candidate_id?: string | null
  created_by?: CurationActorRef | null
  prepared_at: string
  last_worked_at?: string | null
  notes?: string | null
  warnings: string[]
  tags: string[]
}

export interface CurationWorkspaceLayout {
  columns: string[]
}

export interface CurationLayoutHiddenBy {
  field_label: string
  value: string
}

export interface CurationHiddenRecord {
  candidate_id: string
  display_label: string | null
  layout_hidden_by: CurationLayoutHiddenBy | null
  envelope_id: string | null
  envelope_revision: number | null
  validation_state?: string | null
  validation_summary?: string | null
}

export interface CurationReviewSession extends CurationSessionSummary {
  workspace_download_formats?: Record<string, string>
  execution_receipts?: AgentExecutionReceipt[]
  session_version: number
  workspace_layout?: CurationWorkspaceLayout | null
  extraction_results: CurationExtractionResultRecord[]
  extraction_pending_supplements?: PendingSupplement[]
  latest_submission?: CurationSubmissionRecord | null
  submitted_at?: string | null
  paused_at?: string | null
  rejection_reason?: string | null
}

export interface RetiredRecord {
  envelope_id: string
  target_id: string
  object_id: string
  version: number
  reason: string | null
  /** Who retired this record: curator, review, or extractor_recommendation. */
  retired_by?: 'curator' | 'review' | 'extractor_recommendation'
  actor?: { type: string; id: string } | null
  original: { fact_id: string; sha256: string }
  /** Absent when the reviewer or curator retired the record directly. */
  proposal: { fact_id: string; sha256: string } | null
  retirement: { fact_id: string; sha256: string }
}

export interface RetirableRecord {
  envelope_id: string
  object_id: string
  target_id: string
  version: number
  review: string
}

export interface CurationWorkspace {
  review_rows: DomainEnvelopeReviewRowsResponse[]
  entity_tags: EntityTag[]
  retired_records?: RetiredRecord[]
  hidden_records?: CurationHiddenRecord[]
  retirable_records?: RetirableRecord[]
  session: CurationReviewSession
  candidates: CurationCandidate[]
  evidence_anchor_projections?: DomainEnvelopeEvidenceAnchorProjection[]
  validation_summary_projections?: DomainEnvelopeValidationSummaryProjection[]
  active_candidate_id?: string | null
  queue_context?: CurationQueueContext | null
  action_log: CurationActionLogEntry[]
  submission_history: CurationSubmissionRecord[]
  saved_view_context?: CurationSavedView | null
}

export interface CurationSessionStats {
  total_sessions: number
  adapter_count: number
  new_sessions: number
  in_progress_sessions: number
  ready_for_submission_sessions: number
  paused_sessions: number
  submitted_sessions: number
  rejected_sessions: number
  submitted_last_7_days: number
}

export interface CurationSessionListRequest {
  filters?: CurationSessionFilters
  sort_by?: CurationSessionSortField
  sort_direction?: CurationSortDirection
  page?: number
  page_size?: number
  group_by_flow_run?: boolean
}

export interface CurationSessionListResponse {
  sessions: CurationSessionSummary[]
  page_info: CurationPageInfo
  applied_filters: CurationSessionFilters
  sort_by: CurationSessionSortField
  sort_direction: CurationSortDirection
  flow_run_groups: CurationFlowRunSummary[]
}

export interface CurationSessionStatsRequest {
  filters?: CurationSessionFilters
}

export interface CurationSessionStatsResponse {
  stats: CurationSessionStats
  applied_filters: CurationSessionFilters
}

export interface CurationFlowRunListRequest {
  filters?: CurationSessionFilters
}

export interface CurationFlowRunListResponse {
  flow_runs: CurationFlowRunSummary[]
  applied_filters: CurationSessionFilters
}

export interface CurationFlowRunSessionsRequest {
  flow_run_id: string
  filters?: CurationSessionFilters
  page?: number
  page_size?: number
}

export interface CurationFlowRunSessionsResponse {
  flow_run: CurationFlowRunSummary
  sessions: CurationSessionSummary[]
  page_info: CurationPageInfo
}

export interface CurationSavedViewListResponse {
  views: CurationSavedView[]
}

export interface CurationSavedViewCreateRequest {
  name: string
  description?: string | null
  filters: CurationSessionFilters
  sort_by: CurationSessionSortField
  sort_direction: CurationSortDirection
  is_default?: boolean
}

export interface CurationSavedViewCreateResponse {
  view: CurationSavedView
}

export interface CurationSavedViewDeleteResponse {
  deleted_view_id: string
}

export interface CurationNextSessionRequest {
  current_session_id?: string | null
  direction?: CurationQueueNavigationDirection
  filters?: CurationSessionFilters
  sort_by?: CurationSessionSortField
  sort_direction?: CurationSortDirection
}

export interface CurationNextSessionResponse {
  session?: CurationSessionSummary | null
  queue_context: CurationQueueContext
}

export interface CurationWorkspaceRequest {
  session_id: string
  candidate_id?: string | null
  include_action_log?: boolean
  include_submission_history?: boolean
}

export interface CurationWorkspaceResponse {
  workspace: CurationWorkspace
}

export interface CurationBenchmarkDestination {
  destination_id: string
  label: string
}

export interface CurationBenchmarkDestinationListResponse {
  destinations: CurationBenchmarkDestination[]
}

export interface CurationBenchmarkSnapshotCreateRequest {
  expected_revision: number
}

export interface CurationBenchmarkSnapshotCreateResponse {
  snapshot_id: string
  schema_version: 'curation-benchmark-snapshot/v1'
  envelope_revision: number
  envelope_digest: string
  download_path: string
}

export interface CurationBenchmarkHandoffRequest {
  destination_id: string
}

export interface CurationBenchmarkHandoffResponse {
  handoff_id: string
  snapshot_id: string
  destination_id: string
  status: 'succeeded' | 'failed' | 'unknown'
  receipt_id?: string | null
  redirect_path?: string | null
}

export interface CurationSessionCreateRequest {
  document_id: string
  adapter_key: string
  seed_extraction_result_ids?: string[]
  notes?: string | null
}

export interface CurationSessionCreateResponse {
  created: boolean
  workspace: CurationWorkspace
}

export interface CurationDocumentBootstrapRequest {
  adapter_key?: string | null
  flow_run_id?: string | null
  origin_session_id?: string | null
}

export interface CurationDocumentBootstrapResponse {
  created: boolean
  session: CurationReviewSession
}

export interface CurationDocumentBootstrapAvailabilityResponse {
  eligible: boolean
}

export interface CurationSessionUpdateRequest {
  session_id: string
  expected_session_version?: number | null
  intent_owner?: string | null
  intent_generation?: number | null
  status?: CurationSessionStatus | null
  notes?: string | null
  current_candidate_id?: string | null
}

export interface CurationSessionUpdateResponse {
  session: CurationReviewSession
  action_log_entry?: CurationActionLogEntry | null
}

export interface CurationDraftFieldChange {
  field_key: string
  confirm_unresolved?: boolean
  value?: unknown | null
  revert_to_seed?: boolean
}

export interface CurationCandidateDraftUpdateRequest {
  session_id: string
  candidate_id: string
  draft_id: string
  expected_version?: number | null
  field_changes?: CurationDraftFieldChange[]
  notes?: string | null
  autosave?: boolean
}

export interface CurationCandidateDraftUpdateResponse {
  candidate: CurationCandidate
  draft: CurationDraft
  validation_snapshot?: CurationValidationSnapshot | null
  action_log_entry?: CurationActionLogEntry | null
}

export interface CurationCVOptionPresentation {
  primary_label_field?: string | null
  identifier_field?: string | null
  description_field?: string | null
  description_list_field?: string | null
  search_fields?: string[]
  subtitle_field?: string | null
  subtitle_prefix?: string | null
}

export interface CurationCVOption {
  candidate_key: string
  label: string
  details: Record<string, unknown>
}

export interface CurationCVOptionsResponse {
  envelope_revision: number
  current_candidate_key?: string | null
  scope_label?: string | null
  option_presentation?: CurationCVOptionPresentation | null
  options: CurationCVOption[]
}

export interface CurationTypeaheadRouteOption {
  value: string
  label: string
}

export interface CurationTypeaheadRequest {
  object_id: string
  field_path: string
  query: string
  scope_choice?: string | null
  route_choice?: string | null
  include_current_status?: boolean
}

export interface CurationTypeaheadOption {
  candidate_key: string
  label: string
  identifier?: string | null
  synonyms?: string[]
  matched_synonym?: string | null
  details?: Record<string, unknown>
}

export type CurationTypeaheadStatus = 'ok' | 'no_match' | 'query_too_short' | 'unsupported'

export interface CurationTypeaheadResponse {
  status: CurationTypeaheadStatus
  envelope_revision: number
  min_query_chars: number
  debounce_ms?: number
  scope_label?: string | null
  scope_toggle_label?: string | null
  scope_toggle_active?: boolean
  scope_toggle_choice?: string | null
  available_routes?: CurationTypeaheadRouteOption[]
  active_route?: string | null
  unsupported_reason?: string | null
  current_status?: 'valid' | 'obsolete' | 'unverified' | null
  current_warning?: string | null
  options: CurationTypeaheadOption[]
}

export interface CurationEnvelopeFieldPatchRequest {
  session_id: string
  envelope_id: string
  expected_revision: number
  object_id: string
  field_path: string
  operation: CurationEnvelopeFieldPatchOperation
  before?: unknown | null
  confirm_unresolved?: boolean
  value?: unknown | null
  candidate_key?: string | null
  reason?: string | null
  patch_id?: string | null
}

export interface CurationEnvelopeFieldPatchResponse {
  accepted: boolean
  envelope_id: string
  previous_revision: number
  envelope_revision: number
  object_id: string
  object_type?: string | null
  field_path: string
  operation: CurationEnvelopeFieldPatchOperation
  before?: unknown | null
  value?: unknown | null
  projection_ref: DomainEnvelopeProjectionRef
  candidates: CurationCandidate[]
  session?: CurationReviewSession | null
  action_log_entry?: CurationActionLogEntry | null
  history_event_ids: string[]
}

export interface CurationValidationFindingWaiveRequest {
  session_id: string
  envelope_id: string
  expected_revision: number
  finding_id: string
  comment?: string | null
}

export interface CurationValidationFindingWaiveResponse {
  envelope_id: string
  previous_revision: number
  envelope_revision: number
  finding_id: string
  previous_status: string
  new_status: string
  action_log_entry: CurationActionLogEntry
  session: CurationReviewSession
}

export interface CurationCandidateDecisionRequest {
  session_id: string
  candidate_id: string
  action: CurationCandidateAction
  reason?: string | null
  advance_queue?: boolean
}

export interface CurationBulkAcceptResponse {
  candidates: CurationCandidate[]
  entity_tags: EntityTag[]
  session: CurationReviewSession
  action_log: CurationActionLogEntry[]
}

export interface CurationCandidateDecisionResponse {
  entity_tag: EntityTag | null
  candidate: CurationCandidate
  session: CurationReviewSession
  next_candidate_id?: string | null
  action_log_entry: CurationActionLogEntry
}

export interface CurationManualCandidateCreateRequest {
  session_id: string
  agent_revision_id?: string | null
  adapter_key: string
  source?: CurationCandidateSource
  display_label?: string | null
  draft: CurationDraft
  evidence_anchors?: CurationEvidenceRecord[]
}

export interface CurationManualCandidateCreateResponse {
  candidate: CurationCandidate
  session: CurationReviewSession
  action_log_entry: CurationActionLogEntry
}

export interface CurationEvidenceResolveRequest {
  session_id: string
  candidate_id: string
  field_key?: string | null
  anchor: EvidenceAnchor
  replace_existing?: boolean
}

export interface CurationEvidenceResolveResponse {
  evidence_record: CurationEvidenceRecord
  candidate: CurationCandidate
}

export interface CurationManualEvidenceCreateRequest {
  session_id: string
  candidate_id: string
  field_keys?: string[]
  field_group_keys?: string[]
  anchor: EvidenceAnchor
  is_primary?: boolean
}

export interface CurationManualEvidenceCreateResponse {
  evidence_record: CurationEvidenceRecord
  candidate: CurationCandidate
  action_log_entry: CurationActionLogEntry
}

export interface CurationEvidenceRecomputeRequest {
  session_id: string
  candidate_ids?: string[]
  force?: boolean
}

export interface CurationEvidenceRecomputeResponse {
  session: CurationReviewSession
  updated_evidence_records: CurationEvidenceRecord[]
  action_log_entry: CurationActionLogEntry
}

export interface CurationSubmissionPreviewRequest {
  session_id: string
  mode: SubmissionMode
  target_key?: SubmissionTargetKey
  candidate_ids?: string[]
  include_payload?: boolean
  expected_envelope_revisions?: Record<string, number>
}

export interface SubmissionConfirmationSummary {
  groups: {
    heading?: string | null
    fields: {
      label: string
      value: string
      appearance?: 'text' | 'identifier' | 'warning' | 'success'
    }[]
  }[]
  ready_context?: string | null
}

export interface CurationSubmissionPreviewResponse {
  submission: CurationSubmissionRecord
  confirmation_summary?: SubmissionConfirmationSummary | null
  preview_proof?: string | null
  session_validation?: CurationValidationSnapshot | null
}

export interface CurationSubmissionExecuteRequest {
  session_id: string
  idempotency_key: string
  preview_proof: string | null
  target_key: SubmissionTargetKey
  candidate_ids?: string[]
  mode?: SubmissionMode
  expected_envelope_revisions?: Record<string, number>
}

export interface CurationSubmissionExecuteResponse {
  submission: CurationSubmissionRecord
  session: CurationReviewSession
  action_log_entry: CurationActionLogEntry
}

export interface CurationSubmissionRetryRequest {
  submission_id: string
  reason?: string | null
  expected_envelope_revisions?: Record<string, number>
}

export interface CurationSubmissionRetryResponse {
  submission: CurationSubmissionRecord
  action_log_entry: CurationActionLogEntry
}

export interface CurationSubmissionHistoryResponse {
  submission: CurationSubmissionRecord
}

export interface CurationExtractionPersistenceRequest {
  document_id: string
  agent_key: string
  source_kind: CurationExtractionSourceKind
  adapter_key: string
  origin_session_id?: string | null
  trace_id?: string | null
  flow_run_id?: string | null
  user_id?: string | null
  candidate_count?: number
  conversation_summary?: string | null
  payload_json: CurationStructuredPayload
  metadata?: Record<string, unknown>
}

export interface CurationExtractionPersistenceResponse {
  extraction_result: CurationExtractionResultRecord
}

/** One value of a record the automatic review set aside, as a file shows it. */
export interface SetAsideRecordField {
  field_ref: string | null
  label: string
  value: unknown
}

/** A record the automatic review set aside; read-only. */
export interface SetAsideRecord {
  extraction_result_id: string | null
  label: string | null
  review_status: string
  review_reason: string | null
  fields: SetAsideRecordField[]
}

/** One saved flow result with the records its review set aside. */
export interface SetAsideResult {
  extraction_result_id: string
  node_id: string | null
  step: number | null
  agent_name: string | null
  /** False for general results with no saved output fields: files never include their records. */
  review_fields_available: boolean
  /**
   * True when a curator has deferred or rejected one of these records in Review &
   * Curate: records is empty, and the result's files wait for the curator.
   */
  held_by_curator: boolean
  records: SetAsideRecord[]
}

export interface FlowRunSetAsideRecordsResponse {
  flow_run_id: string
  document_id: string
  set_aside_count: number
  results: SetAsideResult[]
}
