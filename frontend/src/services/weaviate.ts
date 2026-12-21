import {
  useQuery,
  useMutation,
  useQueryClient,
  UseQueryOptions,
  UseMutationOptions,
  QueryKey,
} from '@tanstack/react-query';
import type { CurationDocumentReferenceResult } from '../features/curation/types';
import { parseViewerFile, type ViewerFile } from '../components/pdfViewer/viewerFiles';
import { logger } from './logger';
import { clearAllNamespacedChatLocalStorage } from '../lib/chatCacheKeys';
import { buildLoginUrl, saveIntendedPath } from '../lib/authReturnPath';
import { PDF_JOB_LIMIT } from '../features/documents/documentIntakeConfig';
import {
  LISTING_REFUSAL_CODES,
  parseIdentifierSourceListing,
  type IdentifierSourceListing,
  type IdentifierSourceListingResult,
} from '../features/documents/paperSourceFiles';
import {
  DocumentFileRemovalContractError,
  parseDocumentFileRemovalCheckResponse,
  parseDocumentFileRemovalResponse,
  type AddPaperFileInput,
  type AddPaperFilesRequest,
  type ChosenSupplementInput,
  type DocumentFileRemovalCheckResponse,
  type DocumentFileRemovalResponse,
  type FileRemovalRefusalCode,
  type RecognizedSupplementProgressEntry,
  type SupplementJobKind,
  type SupplementJobProgress,
  type SupplementProgressEntry,
  type SupplementState,
  type UnrecognizedSupplementProgressEntry,
} from '../features/documents/supplementProgress';

export { DocumentFileRemovalContractError };
export type {
  AddPaperFileInput,
  AddPaperFilesRequest,
  ChosenSupplementInput,
  DocumentFileRemovalCheckResponse,
  DocumentFileRemovalResponse,
  FileRemovalRefusalCode,
  IdentifierSourceListing,
  IdentifierSourceListingResult,
  RecognizedSupplementProgressEntry,
  SupplementJobKind,
  SupplementJobProgress,
  SupplementProgressEntry,
  SupplementState,
  UnrecognizedSupplementProgressEntry,
};

const API_BASE_URL = '/api/weaviate';

/**
 * Custom error class for authentication failures (401)
 * This allows us to specifically handle auth errors differently from other API errors
 */
export class AuthenticationError extends Error {
  constructor(message: string = 'Authentication required') {
    super(message);
    this.name = 'AuthenticationError';
  }
}

/**
 * HTTP error thrown by `fetchApi` preserving the numeric HTTP status alongside the message.
 */
export class ApiHttpError extends Error {
  readonly httpStatus: number;

  constructor(message: string, httpStatus: number) {
    super(message);
    this.name = 'ApiHttpError';
    this.httpStatus = httpStatus;
  }
}

const handleUnauthorizedResponse = (url: string, method: string, action: string): never => {
  logger.warn('Authentication required - session expired, redirecting to login', {
    component: 'weaviate-service',
    action,
    metadata: {
      url,
      method,
      status: 401,
    },
  });

  // Clear auth-bound browser state before redirecting to login.
  clearAllNamespacedChatLocalStorage();
  const intendedPath = window.location.pathname + window.location.search + window.location.hash;
  saveIntendedPath(intendedPath);

  // Redirect to login endpoint (backend will redirect to Cognito)
  window.location.href = buildLoginUrl(intendedPath);

  // Throw error for any pending promises (though redirect will interrupt execution)
  throw new AuthenticationError('Session expired - redirecting to login');
};

export interface OperationResult {
  success: boolean;
  message: string;
  document_id: string | null;
  operation: string | null;
  error: Record<string, string> | null;
}

interface DocumentChunk {
  id: string;
  documentId: string;
  chunkIndex: number;
  content: string;
  elementType: string;
  pageNumber: number;
  sectionTitle?: string;
  metadata: {
    characterCount: number;
    wordCount: number;
    hasTable: boolean;
    hasImage: boolean;
  };
}

interface RawDocumentSourceProvenance {
  provider?: string | null;
  provider_metadata?: RawDocumentSourceProviderMetadata | null;
  reference_id?: string | null;
  reference_curie?: string | null;
  source_file_id?: string | null;
  pdf_artifact_id?: string | null;
  converted_artifact_id?: string | null;
  external_ids?: Record<string, string | string[]> | null;
  source_md5?: string | null;
  file_class?: string | null;
  file_extension?: string | null;
  artifact_status?: string | null;
  import_status?: string | null;
  imported_at?: string | null;
  access_scope?: string | null;
  access_group_ids?: string[] | null;
  viewer_mode?: string | null;
}

interface RawDocumentSourceProviderMetadata {
  display_label?: string | null;
  short_label?: string | null;
  reference_label_priority?: string[] | null;
  identifier_help_label?: string | null;
  identifier_examples?: string[] | null;
}

interface RawDocumentReferenceLinkSummary {
  provider?: string | null;
  reference_curie?: string | null;
  reference_source?: string | null;
  reference_title?: string | null;
  external_ids?: Record<string, string | string[]> | null;
  linked_at?: string | null;
  provider_supplement_count?: number | null;
}

interface RawDocumentListItem {
  document_id: string;
  user_id: string;
  filename: string;
  title: string | null;
  status: string;
  upload_timestamp: string | null;
  processing_started_at: string | null;
  processing_completed_at: string | null;
  file_size_bytes: number | null;
  weaviate_tenant: string;
  chunk_count: number | null;
  vector_count: number | null;
  ready_file_count?: number | null;
  embedding_status: string;
  error_message: string | null;
  source_provenance: RawDocumentSourceProvenance | null;
  reference_link?: RawDocumentReferenceLinkSummary | null;
}

export interface DocumentListResponse {
  documents: RawDocumentListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface DocumentListData {
  documents: DocumentSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface DocumentListQuery {
  page: number;
  pageSize: number;
  sortBy?: string;
  sortOrder?: 'asc' | 'desc';
  search?: string;
  embeddingStatus?: string[];
  dateFrom?: Date | null;
  dateTo?: Date | null;
  minVectorCount?: number;
  maxVectorCount?: number;
}

export interface DocumentDetailResponse {
  document_id: string;
  job_id: string | null;
  user_id: number;
  filename: string;
  title: string | null;
  status: string;
  upload_timestamp: string;
  processing_started_at: string | null;
  processing_completed_at: string | null;
  file_size_bytes: number | null;
  weaviate_tenant: string;
  chunk_count: number | null;
  ready_file_count?: number | null;
  error_message: string | null;
  source_provenance: RawDocumentSourceProvenance | null;
  reference_link?: RawDocumentReferenceLinkSummary | null;
}

export interface DocumentReferenceLinkSummary {
  provider: string;
  referenceCurie: string;
  referenceSource: 'curator_link';
  referenceTitle: string | null;
  externalIds: Record<string, string | string[]> | null;
  linkedAt: string | null;
  providerSupplementCount: number;
}

export interface DocumentSourceProvenance {
  provider?: string | null;
  providerMetadata?: DocumentSourceProviderMetadata | null;
  referenceId?: string | null;
  referenceCurie?: string | null;
  sourceFileId?: string | null;
  pdfArtifactId?: string | null;
  convertedArtifactId?: string | null;
  externalIds?: Record<string, string | string[]> | null;
  sourceMd5?: string | null;
  fileClass?: string | null;
  fileExtension?: string | null;
  artifactStatus?: string | null;
  importStatus?: string | null;
  importedAt?: string | null;
  accessScope?: string | null;
  accessGroupIds?: string[] | null;
  viewerMode?: string | null;
}

export interface DocumentSourceProviderMetadata {
  displayLabel?: string | null;
  shortLabel?: string | null;
  referenceLabelPriority?: string[] | null;
  identifierHelpLabel?: string | null;
  identifierExamples?: string[] | null;
}

export interface DocumentSourceProviderConfiguration {
  provider: string | null;
  importEnabled: boolean;
  presentation: DocumentSourceProviderMetadata | null;
  importBatchLimit?: number;
}

export interface DocumentReferenceLookupResult {
  found: boolean;
  reference: string;
  normalizedReference: string | null;
  documentId: string | null;
  filename: string | null;
  title: string | null;
  status: string | null;
}

export interface DocumentSummary {
  id: string;
  filename: string;
  title?: string | null;
  fileSize: number | null;
  creationDate: string | null;
  processingStatus: string | null;
  embeddingStatus: string | null;
  errorMessage?: string | null;
  chunkCount: number | null;
  vectorCount: number | null;
  ready_file_count?: number | null;
  sourceProvenance?: DocumentSourceProvenance | null;
  referenceLink?: DocumentReferenceLinkSummary | null;
}

export interface DocumentDetailData {
  document: Omit<DocumentSummary, 'embeddingStatus' | 'vectorCount'>;
}

const ACTIVE_DOCUMENT_STATUSES = new Set([
  'processing',
  'parsing',
  'chunking',
  'embedding',
  'storing',
]);

export const isActiveDocumentStatus = (status: string | null | undefined): boolean =>
  ACTIVE_DOCUMENT_STATUSES.has(String(status || '').toLowerCase());

export interface PdfExtractionHealthStatus {
  status: 'healthy' | 'degraded' | 'unreachable' | 'misconfigured' | 'unknown';
  service_url: string;
  last_checked?: string;
  response_code?: number;
  details?: Record<string, unknown> | null;
  deep_details?: Record<string, unknown> | null;
  deep_response_code?: number;
  worker_state?: string;
  worker_available?: boolean;
  wake_required?: boolean;
  status_details?: Record<string, unknown> | null;
  status_response_code?: number;
  status_error?: string;
  error?: string;
}

export interface PdfExtractionWakeResponse {
  service_url: string;
  wake_response_code: number;
  wake_details?: Record<string, unknown> | null;
  status_response_code?: number;
  status_details?: Record<string, unknown> | null;
  worker_state?: string;
  worker_available?: boolean;
  wake_required?: boolean;
}

export type PdfJobStatus =
  | 'pending'
  | 'running'
  | 'paused'
  | 'completed'
  | 'failed'
  | 'cancel_requested'
  | 'cancelled';

export const ACTIVE_PDF_JOB_STATUSES: readonly PdfJobStatus[] = [
  'pending',
  'running',
  'paused',
  'cancel_requested',
];

export const isActivePdfJobStatus = (status: PdfJobStatus | string | null | undefined): boolean =>
  status === 'pending'
  || status === 'running'
  || status === 'paused'
  || status === 'cancel_requested';

/**
 * Structured refusal error raised by `POST /api/weaviate/documents/{document_id}/files`.
 * Preserves the HTTP status (`422`, `409`, `503`), machine `code`, and optional numeric `limitValue`.
 */
export class AddDocumentSourceFilesError extends Error {
  readonly httpStatus: number;
  readonly code: string | null;
  readonly limitValue: number | null;

  constructor(
    message: string,
    options: {
      httpStatus: number;
      code: string | null;
      limitValue?: number | null;
    },
  ) {
    super(message);
    this.name = 'AddDocumentSourceFilesError';
    this.httpStatus = options.httpStatus;
    this.code = options.code;
    this.limitValue = options.limitValue ?? null;
  }
}

/**
 * Structured refusal error raised by
 * `GET /api/weaviate/documents/{document_id}/files/{file_id}/removal-check` and
 * `DELETE /api/weaviate/documents/{document_id}/files/{file_id}`.
 * Preserves HTTP status, optional machine `code` (`detail.error`), and optional `sessionIds`.
 */
export class DocumentFileRemovalError extends Error {
  readonly httpStatus: number;
  readonly code: string | null;
  readonly sessionIds: readonly string[];

  constructor(
    message: string,
    options: {
      httpStatus: number;
      code: string | null;
      sessionIds?: readonly string[];
    },
  ) {
    super(message);
    this.name = 'DocumentFileRemovalError';
    this.httpStatus = options.httpStatus;
    this.code = options.code;
    this.sessionIds = options.sessionIds ? [...options.sessionIds] : [];
  }
}

export type ProviderSupplementUploadUnavailableReason =
  | 'document_source_import_disabled'
  | 'provider_upload_unsupported'
  | 'no_reference_link'
  | 'curator_token_unavailable'
  | 'no_eligible_group';

export type SupplementUploadDisabledReason =
  | 'paper_not_completed'
  | 'import_in_progress'
  | 'paper_file_limit';

export interface ProviderSupplementUploadOption {
  supported: boolean;
  available: boolean;
  provider: string | null;
  provider_short_label: string | null;
  provider_display_label: string | null;
  reference_curie: string | null;
  reference_source: string | null;
  eligible_groups: string[];
  default_group: string | null;
  default_checked: boolean;
  unavailable_reason: ProviderSupplementUploadUnavailableReason | string | null;
}

export interface SupplementUploadOptionsResponse {
  document_id: string;
  can_upload: boolean;
  upload_disabled_reason: SupplementUploadDisabledReason | string | null;
  allowed_extensions: string[];
  rejected_legacy_extensions: string[];
  max_files_per_paper: number;
  current_file_count: number;
  remaining_file_slots: number;
  max_pdf_bytes: number;
  max_upload_bytes: number;
  provider_upload: ProviderSupplementUploadOption;
}

export const SUPPLEMENT_UPLOAD_CONVERSION_SOURCES = [
  'local_markdown',
  'local_pdfx',
  'provider_conversion',
] as const;

export type SupplementUploadConversionSource =
  (typeof SUPPLEMENT_UPLOAD_CONVERSION_SOURCES)[number];

export interface SupplementUploadResponse {
  status: 'ready' | 'processing';
  document_id?: string | null;
  filename?: string | null;
  conversion_source: SupplementUploadConversionSource;
  saved_to_provider: boolean;
  provider: string | null;
  provider_file_id: string | null;
  warnings: string[];
  file?: ViewerFile | null;
  job_id?: string | null;
  job?: PdfProcessingJob | null;
}

export interface SupplementUploadErrorDetail {
  error: string;
  code: string;
  message: string;
  can_retry_local_only?: boolean;
  provider?: string | null;
  provider_status_code?: number | null;
  eligible_groups?: string[];
}

export interface UploadDocumentSupplementOptions {
  file: File;
  saveToProvider: boolean;
  groupId?: string | null;
  signal?: AbortSignal;
}

/**
 * Structured error raised by `POST /api/weaviate/documents/{document_id}/files/upload`.
 * Preserves HTTP status, structured error/code, curator message, and local-only fallback flag.
 */
export class UploadDocumentSupplementError extends Error {
  readonly httpStatus: number;
  readonly code: string | null;
  readonly error: string | null;
  readonly canRetryLocalOnly: boolean;
  readonly provider: string | null;
  readonly providerStatusCode: number | null;
  readonly eligibleGroups: readonly string[];
  readonly hasEligibleGroups: boolean;

  constructor(
    message: string,
    options: {
      httpStatus: number;
      code?: string | null;
      error?: string | null;
      canRetryLocalOnly?: boolean;
      provider?: string | null;
      providerStatusCode?: number | null;
      eligibleGroups?: readonly string[];
      hasEligibleGroups?: boolean;
    },
  ) {
    super(message);
    this.name = 'UploadDocumentSupplementError';
    this.httpStatus = options.httpStatus;
    this.code = options.code ?? null;
    this.error = options.error ?? null;
    this.canRetryLocalOnly = options.canRetryLocalOnly === true;
    this.provider = options.provider ?? null;
    this.providerStatusCode = options.providerStatusCode ?? null;
    this.eligibleGroups = options.eligibleGroups ? [...options.eligibleGroups] : [];
    this.hasEligibleGroups = options.hasEligibleGroups === true;
  }
}

export interface PdfProcessingJob {
  job_id: string;
  document_id: string;
  user_id: number;
  filename?: string | null;
  status: PdfJobStatus;
  current_stage?: string | null;
  progress_percentage: number;
  message?: string | null;
  process_id?: string | null;
  cancel_requested: boolean;
  error_message?: string | null;
  metadata?: Record<string, unknown> | null;
  created_at: string;
  started_at?: string | null;
  updated_at: string;
  completed_at?: string | null;
}

export interface PdfJobListResponse {
  jobs: PdfProcessingJob[];
  total: number;
  limit: number;
  offset: number;
}

export interface CancelPdfJobResponse {
  success: boolean;
  message: string;
  job: PdfProcessingJob;
}

export type LiteratureImportStatus =
  | 'resolved'
  | 'imported'
  | 'duplicate'
  | 'invalid'
  | 'access_denied'
  | 'conversion_running'
  | 'conversion_failed'
  | 'needs_selection'
  | 'no_source_pdf'
  | 'no_converted_text'
  | 'provider_unavailable';

export interface ReferenceScopeWarning {
  code: string;
  label: string;
  message: string;
  memberGroups: string[];
}

export interface LiteratureImportResult {
  identifier: string;
  normalizedIdentifier: string | null;
  status: LiteratureImportStatus;
  message: string;
  errorCode?: string;
  documentId?: string;
  filename?: string;
  jobId?: string;
  scopeWarning?: ReferenceScopeWarning;
  source?: {
    provider: string;
    viewerMode: 'local_pdf';
    pdfArtifactId: string;
    convertedArtifactId?: string;
    sourceMd5: string | null;
  };
}

export type ImportSourceSupplementChoice =
  Pick<ChosenSupplementInput, 'identifier' | 'provider_file_id'>
  & Partial<Pick<ChosenSupplementInput, 'md5' | 'converted_md5'>>;

/**
 * Structured error thrown by source-identifier resolve/import requests.
 * Preserves HTTP status and structured refusal codes (e.g. 422 `file_not_tickable` /
 * `paper_file_limit` with optional `limit_value`, or 409 / 503 refusals).
 */
export class SourceIdentifierImportError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly limitValue: number | null;

  constructor(
    message: string,
    options: { status: number; code?: string | null; limitValue?: number | null },
  ) {
    super(message);
    this.name = 'SourceIdentifierImportError';
    this.status = options.status;
    this.code = options.code ?? null;
    this.limitValue = options.limitValue ?? null;
  }
}

interface IdentifierImportApiScopeWarning {
  code?: string | null;
  label?: string | null;
  message?: string | null;
  member_groups?: unknown;
}

interface IdentifierImportApiResult {
  identifier: string;
  normalized_identifier?: string | null;
  status: string;
  message: string;
  document_id?: string | null;
  job_id?: string | null;
  filename?: string | null;
  error_code?: string | null;
  existing_document_id?: string | null;
  source_provenance?: Record<string, unknown> | null;
  scope_warning?: IdentifierImportApiScopeWarning | null;
}

export interface IdentifierImportResponse {
  results: LiteratureImportResult[];
  importedCount: number;
}

interface IdentifierImportApiResponse {
  results: IdentifierImportApiResult[];
  imported_count: number;
}

interface RawDocumentSourceProviderConfiguration {
  provider?: string | null;
  import_enabled?: boolean;
  presentation?: RawDocumentSourceProviderMetadata | null;
  import_batch_limit?: number | null;
}

interface RawDocumentReferenceLookupResponse {
  found: boolean;
  reference: string;
  normalized_reference?: string | null;
  document_id?: string | null;
  filename?: string | null;
  title?: string | null;
  status?: string | null;
}

const isValidRawDocumentReferenceLookupResponse = (
  value: unknown,
): value is RawDocumentReferenceLookupResponse => {
  const record = toRecordOrNull(value);
  if (!record) {
    return false;
  }
  return (
    typeof record.found === 'boolean'
    && typeof record.reference === 'string'
    && record.reference.trim().length > 0
  );
};

const toStringOrNull = (value: unknown): string | null => {
  if (typeof value === 'string') {
    return value;
  }
  if (value instanceof Date) {
    return value.toISOString();
  }
  return null;
};

const toRecordOrNull = (value: unknown): Record<string, unknown> | null => {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return null;
};

const toStringArrayOrNull = (value: unknown): string[] | null => {
  if (!Array.isArray(value)) {
    return null;
  }

  const normalized = value
    .map((entry) => (typeof entry === 'string' ? entry.trim() : ''))
    .filter(Boolean);
  return normalized.length > 0 ? normalized : null;
};

const toExternalIdsOrNull = (value: unknown): Record<string, string | string[]> | null => {
  const record = toRecordOrNull(value);
  if (!record) {
    return null;
  }

  const normalized = Object.entries(record).reduce<Record<string, string | string[]>>(
    (acc, [key, item]) => {
      if (typeof item === 'string' && item.trim()) {
        acc[key] = item;
      } else if (Array.isArray(item)) {
        const values = item
          .map((entry) => (typeof entry === 'string' ? entry : null))
          .filter((entry): entry is string => Boolean(entry));
        if (values.length > 0) {
          acc[key] = values;
        }
      }
      return acc;
    },
    {}
  );

  return Object.keys(normalized).length > 0 ? normalized : null;
};

const normalizeDocumentSourceProviderMetadata = (
  value: unknown
): DocumentSourceProviderMetadata | null => {
  const record = toRecordOrNull(value);
  if (!record) {
    return null;
  }

  const rawReferenceLabelPriority = record.reference_label_priority;
  const referenceLabelPriority = Array.isArray(rawReferenceLabelPriority)
    ? rawReferenceLabelPriority.filter(
        (entry): entry is string => typeof entry === 'string' && Boolean(entry.trim())
      )
    : null;
  const rawIdentifierExamples = record.identifier_examples;
  const identifierExamples = Array.isArray(rawIdentifierExamples)
    ? rawIdentifierExamples.filter(
        (entry): entry is string => typeof entry === 'string' && Boolean(entry.trim())
      )
    : null;
  const metadata: DocumentSourceProviderMetadata = {
    displayLabel: toStringOrNull(record.display_label),
    referenceLabelPriority:
      referenceLabelPriority && referenceLabelPriority.length > 0
        ? referenceLabelPriority
        : null,
  };
  const shortLabel = toStringOrNull(record.short_label);
  if (shortLabel) {
    metadata.shortLabel = shortLabel;
  }
  const identifierHelpLabel = toStringOrNull(record.identifier_help_label);
  if (identifierHelpLabel) {
    metadata.identifierHelpLabel = identifierHelpLabel;
  }
  if (identifierExamples && identifierExamples.length > 0) {
    metadata.identifierExamples = identifierExamples;
  }

  return metadata.displayLabel
    || metadata.shortLabel
    || metadata.referenceLabelPriority
    || metadata.identifierHelpLabel
    || metadata.identifierExamples
    ? metadata
    : null;
};

export const normalizeDocumentSourceProvenance = (
  raw: RawDocumentSourceProvenance | null | undefined,
): DocumentSourceProvenance | null => {
  if (!raw) {
    return null;
  }

  const normalized: DocumentSourceProvenance = {
    provider: toStringOrNull(raw.provider),
    providerMetadata:
      normalizeDocumentSourceProviderMetadata(raw.provider_metadata),
    referenceId: toStringOrNull(raw.reference_id),
    referenceCurie: toStringOrNull(raw.reference_curie),
    sourceFileId: toStringOrNull(raw.source_file_id),
    pdfArtifactId: toStringOrNull(raw.pdf_artifact_id),
    convertedArtifactId: toStringOrNull(raw.converted_artifact_id),
    externalIds: toExternalIdsOrNull(raw.external_ids),
    sourceMd5: toStringOrNull(raw.source_md5),
    fileClass: toStringOrNull(raw.file_class),
    fileExtension: toStringOrNull(raw.file_extension),
    artifactStatus: toStringOrNull(raw.artifact_status),
    importStatus: toStringOrNull(raw.import_status),
    importedAt: toStringOrNull(raw.imported_at),
    accessScope: toStringOrNull(raw.access_scope),
    accessGroupIds: toStringArrayOrNull(raw.access_group_ids),
    viewerMode: toStringOrNull(raw.viewer_mode),
  };

  return normalized.provider ? normalized : null;
};

export const normalizeDocumentReferenceLink = (
  raw: RawDocumentReferenceLinkSummary | null | undefined,
): DocumentReferenceLinkSummary | null => {
  if (!raw) {
    return null;
  }

  const provider = toStringOrNull(raw.provider)?.trim() || null;
  const referenceCurie = toStringOrNull(raw.reference_curie)?.trim() || null;
  if (!provider || !referenceCurie) {
    return null;
  }

  const rawCount = raw.provider_supplement_count;
  const providerSupplementCount =
    typeof rawCount === 'number' && Number.isInteger(rawCount) && rawCount > 0 ? rawCount : 0;

  return {
    provider,
    referenceCurie,
    referenceSource: 'curator_link',
    referenceTitle: toStringOrNull(raw.reference_title),
    externalIds: toExternalIdsOrNull(raw.external_ids),
    linkedAt: toStringOrNull(raw.linked_at),
    providerSupplementCount,
  };
};

export const normalizeDocumentListResponse = (
  response: DocumentListResponse
): DocumentListData => ({
  documents: response.documents.map((document) => ({
    id: document.document_id,
    filename: document.filename,
    title: document.title,
    fileSize: document.file_size_bytes,
    creationDate: document.upload_timestamp,
    processingStatus: document.status.toLowerCase(),
    embeddingStatus: document.embedding_status,
    errorMessage: document.error_message,
    chunkCount: document.chunk_count,
    vectorCount: document.vector_count,
    ...(document.ready_file_count !== undefined
      ? { ready_file_count: document.ready_file_count }
      : {}),
    sourceProvenance: normalizeDocumentSourceProvenance(document.source_provenance),
    ...(document.reference_link !== undefined
      ? { referenceLink: normalizeDocumentReferenceLink(document.reference_link) }
      : {}),
  })),
  total: response.total,
  limit: response.limit,
  offset: response.offset,
});

export const normalizeDocumentDetailResponse = (
  payload: DocumentDetailResponse
): DocumentDetailData => {
  return {
    document: {
      id: payload.document_id,
      filename: payload.filename,
      title: payload.title,
      fileSize: payload.file_size_bytes,
      creationDate: payload.upload_timestamp,
      processingStatus: payload.status.toLowerCase(),
      errorMessage: payload.error_message,
      chunkCount: payload.chunk_count,
      ...(payload.ready_file_count !== undefined
        ? { ready_file_count: payload.ready_file_count }
        : {}),
      sourceProvenance: normalizeDocumentSourceProvenance(payload.source_provenance),
      ...(payload.reference_link !== undefined
        ? { referenceLink: normalizeDocumentReferenceLink(payload.reference_link) }
        : {}),
    },
  };
};

export interface DocumentFilter {
  searchTerm?: string;
  embeddingStatus?: string[];
  dateFrom?: Date | null;
  dateTo?: Date | null;
  minVectorCount?: number;
  maxVectorCount?: number;
}

interface ChunkingStrategy {
  strategyName: string;
  chunkingMethod: string;
  maxCharacters: number;
  overlapCharacters: number;
  includeMetadata: boolean;
  excludeElementTypes: string[];
}

interface EmbeddingConfiguration {
  modelProvider: string;
  modelName: string;
  dimensions: number;
  batchSize: number;
}

interface WeaviateSettings {
  collectionName: string;
  schemaVersion: string;
  replicationFactor: number;
  consistency: string;
  vectorIndexType: string;
}

interface SettingsResponse {
  embedding: EmbeddingConfiguration;
  database: WeaviateSettings;
  availableModels: {
    provider: string;
    models: Array<{ name: string; dimensions: number }>;
  }[];
}

export const fetchApi = async <T>(
  path: string,
  options?: RequestInit
): Promise<T> => {
  const url = `${API_BASE_URL}${path}`;
  const method = options?.method || 'GET';

  // Start API call logging
  logger.logApiCall(method, url);

  try {
    const response = await fetch(url, {
      ...options,
      credentials: 'include', // Include httpOnly cookies for authentication
      headers: {
        'Content-Type': 'application/json',
        ...options?.headers,
      },
    });

    if (!response.ok) {
      // Special handling for 401 Unauthorized - session expired or invalid
      if (response.status === 401) {
        handleUnauthorizedResponse(url, method, 'fetchApi');
      }

      const error = await response.json().catch(() => ({
        message: `HTTP error! status: ${response.status}`,
      }));

      const detailMessage = typeof error.detail === 'string'
        ? error.detail
        : error.detail && typeof error.detail === 'object' && typeof error.detail.message === 'string'
          ? error.detail.message
          : undefined;
      const errorMessage = detailMessage || error.message || `Failed to fetch ${path}`;

      // Log API error
      logger.error('API request failed', new Error(errorMessage), {
        component: 'weaviate-service',
        action: 'fetchApi',
        metadata: {
          url,
          method,
          status: response.status,
          error: error,
        },
      });

      throw new ApiHttpError(errorMessage, response.status);
    }

    const data = await response.json();

    // Log successful API response
    logger.debug('API request successful', {
      component: 'weaviate-service',
      action: 'fetchApi',
      metadata: {
        url,
        method,
        status: response.status,
      },
    });

    return data;
  } catch (error) {
    const isAbortError = typeof error === 'object' && error !== null &&
      'name' in error && error.name === 'AbortError';
    if (!isAbortError) {
      // Log network or parsing errors. Request cancellation is expected control flow.
      logger.error('API request failed', error as Error, {
        component: 'weaviate-service',
        action: 'fetchApi',
        metadata: {
          url,
          method,
        },
      });
    }
    throw error;
  }
};

const identifierStatusFromApiResult = (
  result: IdentifierImportApiResult,
): LiteratureImportStatus => {
  if (result.status === 'resolved' || result.status === 'imported' || result.status === 'duplicate') {
    return result.status;
  }

  // Backend source-identifier results use the document_source_* namespace;
  // uncontracted short aliases are intentionally not accepted here.
  switch (result.error_code) {
    case 'document_source_access_denied':
      return 'access_denied';
    case 'document_source_unavailable':
    case 'document_source_curator_token_unavailable':
    case 'document_source_import_unavailable':
      return 'provider_unavailable';
    case 'document_source_conversion_running':
      return 'conversion_running';
    case 'document_source_conversion_failed':
      return 'conversion_failed';
    case 'document_source_ambiguous_match':
      return 'needs_selection';
    case 'document_source_no_source_artifact':
      return 'no_source_pdf';
    case 'document_source_no_converted_text':
      return 'no_converted_text';
    default:
      return 'invalid';
  }
};

const toNonEmptyTrimmedString = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
};

const normalizeReferenceScopeWarning = (
  raw: IdentifierImportApiScopeWarning | null | undefined,
): ReferenceScopeWarning | undefined => {
  if (raw === null || raw === undefined) {
    return undefined;
  }
  const record = toRecordOrNull(raw);
  if (!record) {
    throw new Error('Document-source scope_warning must be an object.');
  }
  const code = toNonEmptyTrimmedString(record.code);
  const label = toNonEmptyTrimmedString(record.label);
  const message = toNonEmptyTrimmedString(record.message);
  if (!code || !label || !message) {
    throw new Error('Document-source scope_warning is missing required code, label, or message.');
  }
  let memberGroups: string[] = [];
  if (record.member_groups !== undefined && record.member_groups !== null) {
    if (!Array.isArray(record.member_groups)) {
      throw new Error('Document-source scope_warning member_groups must be an array of strings.');
    }
    memberGroups = record.member_groups.map((entry) => {
      const normalized = toNonEmptyTrimmedString(entry);
      if (normalized === null) {
        throw new Error('Document-source scope_warning member_groups entries must be non-empty strings.');
      }
      return normalized;
    });
  }
  return {
    code,
    label,
    message,
    memberGroups,
  };
};

const normalizeIdentifierImportResult = (
  result: IdentifierImportApiResult,
): LiteratureImportResult => {
  const provenance = toRecordOrNull(result.source_provenance);
  const viewerMode = provenance ? toStringOrNull(provenance.viewer_mode) : null;
  // Provenance is canonicalized around provider-neutral artifact IDs. The
  // obsolete *_referencefile_id aliases are deliberately not normalized.
  const pdfArtifactId = provenance ? toStringOrNull(provenance.pdf_artifact_id) : null;
  const provider = provenance ? toStringOrNull(provenance.provider) : null;
  const scopeWarning = normalizeReferenceScopeWarning(result.scope_warning);

  if (typeof result.message !== 'string') {
    throw new Error('Document-source result is missing its required message.');
  }
  if (viewerMode === 'local_pdf' && pdfArtifactId && !provider) {
    throw new Error('Local PDF provenance is missing its required provider.');
  }

  return {
    identifier: result.identifier,
    normalizedIdentifier: result.normalized_identifier ?? null,
    status: identifierStatusFromApiResult(result),
    message: result.message,
    ...(typeof result.error_code === 'string' && result.error_code.trim()
      ? { errorCode: result.error_code.trim() }
      : {}),
    ...(scopeWarning ? { scopeWarning } : {}),
    documentId: result.document_id ?? result.existing_document_id ?? undefined,
    filename: result.filename ?? undefined,
    jobId: result.job_id ?? undefined,
    source: viewerMode === 'local_pdf' && pdfArtifactId && provider
      ? {
          provider,
          viewerMode: 'local_pdf',
          pdfArtifactId,
          convertedArtifactId: toStringOrNull(provenance?.converted_artifact_id) ?? undefined,
          sourceMd5: toStringOrNull(provenance?.source_md5),
        }
      : undefined,
  };
};

const toPositiveIntegerOrNull = (value: unknown): number | null => (
  typeof value === 'number' && Number.isInteger(value) && value >= 1 ? value : null
);

const postIdentifierBatch = async (
  action: 'resolve' | 'import',
  rawIdentifiers: string,
  supplements?: ReadonlyArray<ImportSourceSupplementChoice>,
): Promise<IdentifierImportResponse> => {
  const requestBody: {
    identifiers: string;
    supplements?: Array<{
      identifier: string;
      provider_file_id: string;
      md5: string | null;
      converted_md5: string | null;
    }>;
  } = { identifiers: rawIdentifiers };

  if (action === 'import' && supplements && supplements.length > 0) {
    // Serialize ONLY the exact I6 fields accepted by DocumentSourceSupplementChoice (extra="forbid").
    requestBody.supplements = supplements.map((choice) => ({
      identifier: choice.identifier,
      provider_file_id: choice.provider_file_id,
      md5: choice.md5 ?? null,
      converted_md5: choice.converted_md5 ?? null,
    }));
  }

  const response = await fetch(`${API_BASE_URL}/documents/${action}/source-identifiers`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(requestBody),
  });

  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const rawDetail = toRecordOrNull(payload)?.detail;
    if (typeof rawDetail === 'string') {
      const trimmedDetail = rawDetail.trim();
      const disabledCode =
        response.status === 503 && trimmedDetail.toLowerCase() === 'document-source import is disabled'
          ? 'document_source_import_disabled'
          : null;
      throw new SourceIdentifierImportError(
        trimmedDetail || 'Failed to process source identifiers.',
        { status: response.status, code: disabledCode },
      );
    }
    const detailRecord = toRecordOrNull(rawDetail);
    if (detailRecord) {
      const code =
        (typeof detailRecord.code === 'string' && detailRecord.code.trim())
        || (typeof detailRecord.error === 'string' && detailRecord.error.trim())
        || null;
      const limitValue = toPositiveIntegerOrNull(detailRecord.limit_value);
      const detailMessage =
        typeof detailRecord.message === 'string' && detailRecord.message.trim()
          ? detailRecord.message.trim()
          : null;
      const defaultMessage = code === 'document_source_import_disabled'
        ? 'Document-source import is disabled.'
        : code
          ? `Request refused (${code}).`
          : 'Failed to process source identifiers.';
      throw new SourceIdentifierImportError(detailMessage ?? defaultMessage, {
        status: response.status,
        code,
        limitValue,
      });
    }
    throw new SourceIdentifierImportError('Failed to process source identifiers.', {
      status: response.status,
    });
  }

  const payload = await response.json();
  const apiResponse = payload as IdentifierImportApiResponse;
  if (!Array.isArray(apiResponse.results) || typeof apiResponse.imported_count !== 'number') {
    throw new Error('Document-source response is missing required batch fields.');
  }
  return {
    results: apiResponse.results.map(normalizeIdentifierImportResult),
    importedCount: apiResponse.imported_count,
  };
};

export const resolveSourceIdentifiers = (
  rawIdentifiers: string,
): Promise<IdentifierImportResponse> => postIdentifierBatch('resolve', rawIdentifiers);

export const importSourceIdentifiers = (
  rawIdentifiers: string,
  supplements?: ReadonlyArray<ImportSourceSupplementChoice>,
): Promise<IdentifierImportResponse> => postIdentifierBatch('import', rawIdentifiers, supplements);

export const fetchDocumentSourceFiles = async (
  identifier: string,
  signal?: AbortSignal,
): Promise<IdentifierSourceListingResult> => {
  const response = await fetch(
    `${API_BASE_URL}/document-sources/files?identifier=${encodeURIComponent(identifier)}`,
    {
      credentials: 'include',
      signal,
    },
  );
  const payload = await response.json().catch(() => null);
  if (response.ok) {
    return { kind: 'listing', listing: parseIdentifierSourceListing(payload) };
  }
  const detail = toRecordOrNull(toRecordOrNull(payload)?.detail);
  const rawCode = detail?.error;
  const refusal = LISTING_REFUSAL_CODES.find((candidate) => candidate === rawCode);
  if (refusal !== undefined) {
    return { kind: 'refused', code: refusal, httpStatus: response.status };
  }
  throw new Error(`Failed to list the paper's files in the provider (${response.status})`);
};

export const fetchDocumentSourceProviderConfiguration = async (
  options?: RequestInit,
): Promise<DocumentSourceProviderConfiguration> => {
  const response = await fetchApi<RawDocumentSourceProviderConfiguration>(
    '/documents/source-provider',
    options,
  );
  const importBatchLimit = toPositiveIntegerOrNull(response.import_batch_limit);
  return {
    provider: toStringOrNull(response.provider),
    importEnabled: response.import_enabled === true,
    presentation: normalizeDocumentSourceProviderMetadata(response.presentation),
    ...(importBatchLimit !== null ? { importBatchLimit } : {}),
  };
};

export const lookupDocumentByReference = async (
  reference: string,
  options?: RequestInit,
): Promise<DocumentReferenceLookupResult> => {
  const response = await fetchApi<unknown>(
    `/documents/lookup-by-reference?reference=${encodeURIComponent(reference)}`,
    options,
  );
  // Backend DocumentReferenceLookupResponse always emits required boolean `found`
  // and non-empty string `reference`; reject malformed payloads instead of
  // falling back to `found: false` or substituting the input reference.
  if (!isValidRawDocumentReferenceLookupResponse(response)) {
    throw new Error(
      `Library lookup for ${reference} returned an invalid response. Try again or continue to Add Literature.`,
    );
  }
  return {
    found: response.found,
    reference: response.reference,
    normalizedReference: toStringOrNull(response.normalized_reference),
    documentId: toStringOrNull(response.document_id),
    filename: toStringOrNull(response.filename),
    title: toStringOrNull(response.title),
    status: toStringOrNull(response.status),
  };
};

export const findLibraryDocumentReference = async (
  documentId: string,
  identifier: string,
): Promise<CurationDocumentReferenceResult> =>
  fetchApi<CurationDocumentReferenceResult>(
    `/documents/${encodeURIComponent(documentId)}/reference/find`,
    {
      method: 'POST',
      body: JSON.stringify({ identifier }),
    },
  );

export const linkLibraryDocumentReference = async (
  documentId: string,
  identifier: string,
): Promise<CurationDocumentReferenceResult> =>
  fetchApi<CurationDocumentReferenceResult>(
    `/documents/${encodeURIComponent(documentId)}/reference`,
    {
      method: 'PUT',
      body: JSON.stringify({ identifier }),
    },
  );

export const unlinkLibraryDocumentReference = async (
  documentId: string,
): Promise<CurationDocumentReferenceResult> =>
  fetchApi<CurationDocumentReferenceResult>(
    `/documents/${encodeURIComponent(documentId)}/reference`,
    {
      method: 'DELETE',
    },
  );

export const addDocumentSourceFiles = async (
  documentId: string,
  request: AddPaperFilesRequest,
  options?: RequestInit,
): Promise<PdfProcessingJob> => {
  const payloadBody: AddPaperFilesRequest = {
    files: request.files.map(({ provider_file_id, md5, converted_md5 }) => ({
      provider_file_id,
      md5,
      converted_md5,
    })),
  };

  const url = `${API_BASE_URL}/documents/${encodeURIComponent(documentId)}/files`;
  const response = await fetch(
    url,
    {
      ...options,
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        ...options?.headers,
      },
      body: JSON.stringify(payloadBody),
    },
  );

  if (response.status === 401) {
    handleUnauthorizedResponse(url, 'POST', 'addDocumentSourceFiles');
  }

  const payload = await response.json().catch(() => null);

  if (!response.ok) {
    const payloadRecord = toRecordOrNull(payload);
    const detailRecord = toRecordOrNull(payloadRecord?.detail);
    const rawCode = detailRecord?.error;
    const code = typeof rawCode === 'string' && rawCode.trim().length > 0 ? rawCode.trim() : null;
    const rawLimit = detailRecord?.limit_value;
    const limitValue =
      typeof rawLimit === 'number' && Number.isInteger(rawLimit) ? rawLimit : null;
    const detailMessage =
      detailRecord && typeof detailRecord.message === 'string' && detailRecord.message.trim().length > 0
        ? detailRecord.message.trim()
        : typeof payloadRecord?.detail === 'string' && payloadRecord.detail.trim().length > 0
          ? payloadRecord.detail.trim()
          : undefined;
    throw new AddDocumentSourceFilesError(
      detailMessage || code || `Failed to add files to paper (${response.status})`,
      {
        httpStatus: response.status,
        code,
        limitValue,
      },
    );
  }

  const jobRecord = toRecordOrNull(payload);
  if (
    !jobRecord
    || typeof jobRecord.job_id !== 'string'
    || jobRecord.job_id.trim().length === 0
    || typeof jobRecord.document_id !== 'string'
    || jobRecord.document_id.trim().length === 0
    || typeof jobRecord.status !== 'string'
  ) {
    throw new Error('Add files response is missing required job fields.');
  }

  return payload as PdfProcessingJob;
};

const buildDocumentFileRemovalError = (
  status: number,
  payload: unknown,
  fallbackLabel: string,
): DocumentFileRemovalError => {
  const payloadRecord = toRecordOrNull(payload);
  const detailRecord = toRecordOrNull(payloadRecord?.detail);
  const rawCode = detailRecord?.error;
  const code = typeof rawCode === 'string' && rawCode.trim().length > 0 ? rawCode.trim() : null;
  const rawSessionIds = detailRecord?.session_ids;
  const sessionIds =
    Array.isArray(rawSessionIds)
    && rawSessionIds.every((entry): entry is string => typeof entry === 'string' && entry.trim().length > 0)
      ? rawSessionIds
      : [];
  return new DocumentFileRemovalError(
    code || `${fallbackLabel} (${status})`,
    {
      httpStatus: status,
      code,
      sessionIds,
    },
  );
};

export const checkDocumentFileRemoval = async (
  documentId: string,
  fileId: string,
  signal?: AbortSignal,
): Promise<DocumentFileRemovalCheckResponse> => {
  const url = `${API_BASE_URL}/documents/${encodeURIComponent(documentId)}/files/${encodeURIComponent(fileId)}/removal-check`;
  const response = await fetch(url, {
    method: 'GET',
    credentials: 'include',
    signal,
  });

  if (response.status === 401) {
    handleUnauthorizedResponse(url, 'GET', 'checkDocumentFileRemoval');
  }

  if (!response.ok) {
    const errorPayload = await response.json().catch(() => null);
    throw buildDocumentFileRemovalError(response.status, errorPayload, 'File removal check failed');
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new DocumentFileRemovalContractError('Removal check response was not valid JSON');
  }

  const parsed = parseDocumentFileRemovalCheckResponse(payload);
  if (parsed.document_id !== documentId || parsed.file_id !== fileId) {
    throw new DocumentFileRemovalContractError('Removal check response names a different paper or file');
  }
  return parsed;
};

export const removeDocumentFile = async (
  documentId: string,
  fileId: string,
  signal?: AbortSignal,
): Promise<DocumentFileRemovalResponse> => {
  const url = `${API_BASE_URL}/documents/${encodeURIComponent(documentId)}/files/${encodeURIComponent(fileId)}`;
  const response = await fetch(url, {
    method: 'DELETE',
    credentials: 'include',
    signal,
  });

  if (response.status === 401) {
    handleUnauthorizedResponse(url, 'DELETE', 'removeDocumentFile');
  }

  if (!response.ok) {
    const errorPayload = await response.json().catch(() => null);
    throw buildDocumentFileRemovalError(response.status, errorPayload, 'File removal failed');
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new DocumentFileRemovalContractError('File removal response was not valid JSON');
  }

  const parsed = parseDocumentFileRemovalResponse(payload);
  if (parsed.document_id !== documentId || parsed.file_id !== fileId) {
    throw new DocumentFileRemovalContractError('File removal response names a different paper or file');
  }
  return parsed;
};

const parseResponseJsonSafe = async (
  response: Response,
  action: string,
): Promise<unknown> => {
  try {
    if (typeof response.text === 'function') {
      const rawText = await response.text();
      if (!rawText.trim()) {
        return null;
      }
      return JSON.parse(rawText) as unknown;
    }
    return await response.json();
  } catch (error) {
    logger.warn('Failed to parse JSON response payload', {
      component: 'weaviate-service',
      action,
      metadata: {
        status: response.status,
        parseError: error instanceof Error ? error.message : String(error),
      },
    });
    return null;
  }
};

const toNonNegativeInt = (value: unknown, fieldName: string): number => {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) {
    throw new Error(`Upload options field "${fieldName}" must be a non-negative integer.`);
  }
  return value;
};

const toNonEmptyStringList = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((entry) => (typeof entry === 'string' ? entry.trim() : ''))
    .filter((entry) => entry.length > 0);
};

export const fetchSupplementUploadOptions = async (
  documentId: string,
  signal?: AbortSignal,
): Promise<SupplementUploadOptionsResponse> => {
  const payload = await fetchApi<unknown>(
    `/documents/${encodeURIComponent(documentId)}/files/upload-options`,
    signal ? { signal } : undefined,
  );
  const record = toRecordOrNull(payload);
  const providerRecord = toRecordOrNull(record?.provider_upload);
  if (
    !record
    || typeof record.document_id !== 'string'
    || record.document_id.trim().length === 0
    || typeof record.can_upload !== 'boolean'
    || !providerRecord
    || typeof providerRecord.supported !== 'boolean'
    || typeof providerRecord.available !== 'boolean'
    || typeof providerRecord.default_checked !== 'boolean'
  ) {
    throw new Error('Supplement upload options response is missing required fields.');
  }

  return {
    document_id: record.document_id,
    can_upload: record.can_upload,
    upload_disabled_reason: toStringOrNull(record.upload_disabled_reason),
    allowed_extensions: toNonEmptyStringList(record.allowed_extensions),
    rejected_legacy_extensions: toNonEmptyStringList(record.rejected_legacy_extensions),
    max_files_per_paper: toNonNegativeInt(record.max_files_per_paper, 'max_files_per_paper'),
    current_file_count: toNonNegativeInt(record.current_file_count, 'current_file_count'),
    remaining_file_slots: toNonNegativeInt(record.remaining_file_slots, 'remaining_file_slots'),
    max_pdf_bytes: toNonNegativeInt(record.max_pdf_bytes, 'max_pdf_bytes'),
    max_upload_bytes: toNonNegativeInt(record.max_upload_bytes, 'max_upload_bytes'),
    provider_upload: {
      supported: providerRecord.supported,
      available: providerRecord.available,
      provider: toStringOrNull(providerRecord.provider),
      provider_short_label: toStringOrNull(providerRecord.provider_short_label),
      provider_display_label: toStringOrNull(providerRecord.provider_display_label),
      reference_curie: toStringOrNull(providerRecord.reference_curie),
      reference_source: toStringOrNull(providerRecord.reference_source),
      eligible_groups: toNonEmptyStringList(providerRecord.eligible_groups),
      default_group: toStringOrNull(providerRecord.default_group),
      default_checked: providerRecord.default_checked,
      unavailable_reason: toStringOrNull(providerRecord.unavailable_reason),
    },
  };
};

export const uploadDocumentSupplement = async (
  documentId: string,
  options: UploadDocumentSupplementOptions,
): Promise<SupplementUploadResponse> => {
  const url = `${API_BASE_URL}/documents/${encodeURIComponent(documentId)}/files/upload`;
  const formData = new FormData();
  formData.append('file', options.file);
  formData.append('save_to_provider', options.saveToProvider ? 'true' : 'false');
  const trimmedGroupId = options.groupId?.trim();
  if (options.saveToProvider && trimmedGroupId) {
    formData.append('group_id', trimmedGroupId);
  }

  logger.logApiCall('POST', url);

  let response: Response;
  try {
    response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      body: formData,
      signal: options.signal,
    });
  } catch (error) {
    const aborted = typeof error === 'object' && error !== null
      && 'name' in error && (error as { name?: unknown }).name === 'AbortError';
    if (!aborted) {
      logger.error('Supplement upload network failure', error as Error, {
        component: 'weaviate-service',
        action: 'uploadDocumentSupplement',
        metadata: { url, documentId },
      });
    }
    throw error;
  }

  const payload = await parseResponseJsonSafe(response, 'uploadDocumentSupplement');
  const payloadRecord = toRecordOrNull(payload);

  if (!response.ok) {
    const detailRecord = toRecordOrNull(payloadRecord?.detail);
    const rawCode =
      (typeof detailRecord?.code === 'string' && detailRecord.code.trim())
      || (typeof detailRecord?.error === 'string' && detailRecord.error.trim())
      || null;
    const rawError =
      (typeof detailRecord?.error === 'string' && detailRecord.error.trim())
      || rawCode;

    if (response.status === 401 && rawCode === null) {
      handleUnauthorizedResponse(url, 'POST', 'uploadDocumentSupplement');
    }

    const detailMessage =
      (typeof detailRecord?.message === 'string' && detailRecord.message.trim())
      || (typeof payloadRecord?.detail === 'string' && payloadRecord.detail.trim())
      || (typeof payloadRecord?.message === 'string' && payloadRecord.message.trim())
      || `Failed to upload supplemental file (${response.status})`;
    const providerStatusCode =
      typeof detailRecord?.provider_status_code === 'number'
      && Number.isInteger(detailRecord.provider_status_code)
        ? detailRecord.provider_status_code
        : null;
    const hasEligibleGroups = Array.isArray(detailRecord?.eligible_groups);
    const eligibleGroups = toNonEmptyStringList(detailRecord?.eligible_groups);

    logger.error('Supplement upload request failed', new Error(detailMessage), {
      component: 'weaviate-service',
      action: 'uploadDocumentSupplement',
      metadata: {
        url,
        documentId,
        status: response.status,
        code: rawCode,
        canRetryLocalOnly: detailRecord?.can_retry_local_only === true,
      },
    });

    throw new UploadDocumentSupplementError(detailMessage, {
      httpStatus: response.status,
      code: rawCode,
      error: rawError,
      canRetryLocalOnly: detailRecord?.can_retry_local_only === true,
      provider: toStringOrNull(detailRecord?.provider),
      providerStatusCode,
      eligibleGroups,
      hasEligibleGroups,
    });
  }

  if (
    !payloadRecord
    || (payloadRecord.status !== 'ready' && payloadRecord.status !== 'processing')
    || typeof payloadRecord.saved_to_provider !== 'boolean'
  ) {
    throw new Error('Supplement upload response is missing required fields.');
  }

  if (payloadRecord.status === 'ready' && response.status !== 201) {
    throw new Error(`Ready supplement upload response must return HTTP 201 (got ${response.status}).`);
  }
  if (payloadRecord.status === 'processing' && response.status !== 202) {
    throw new Error(`Processing supplement upload response must return HTTP 202 (got ${response.status}).`);
  }

  const rawConversionSource = toStringOrNull(payloadRecord.conversion_source);
  const conversionSource = SUPPLEMENT_UPLOAD_CONVERSION_SOURCES.find(
    (candidate) => candidate === rawConversionSource,
  );
  if (!conversionSource) {
    throw new Error('Supplement upload response has an invalid conversion_source.');
  }

  let parsedFile: ViewerFile | null = null;
  if (payloadRecord.status === 'ready') {
    if (!payloadRecord.file) {
      throw new Error('Ready supplement upload response is missing its required file payload.');
    }
    parsedFile = parseViewerFile(payloadRecord.file);
  } else if (payloadRecord.file !== undefined && payloadRecord.file !== null) {
    parsedFile = parseViewerFile(payloadRecord.file);
  }

  let parsedJob: PdfProcessingJob | null = null;
  let resolvedJobId = toStringOrNull(payloadRecord.job_id);
  if (payloadRecord.status === 'processing') {
    const jobRecord = toRecordOrNull(payloadRecord.job);
    if (
      !jobRecord
      || typeof jobRecord.job_id !== 'string'
      || jobRecord.job_id.trim().length === 0
      || typeof jobRecord.document_id !== 'string'
      || jobRecord.document_id.trim().length === 0
      || typeof jobRecord.status !== 'string'
      || jobRecord.status.trim().length === 0
    ) {
      throw new Error('Processing supplement upload response is missing its required job payload.');
    }
    if (jobRecord.document_id !== documentId) {
      throw new Error('Processing supplement upload response job belongs to a different document.');
    }
    if (resolvedJobId !== null && resolvedJobId !== jobRecord.job_id) {
      throw new Error('Processing supplement upload response has mismatched job_id and job.job_id.');
    }
    parsedJob = payloadRecord.job as PdfProcessingJob;
    resolvedJobId = resolvedJobId ?? jobRecord.job_id;
  } else if (payloadRecord.job !== undefined && payloadRecord.job !== null) {
    parsedJob = payloadRecord.job as PdfProcessingJob;
  }

  const rawWarnings = Array.isArray(payloadRecord.warnings)
    ? payloadRecord.warnings
      .filter((entry): entry is string => typeof entry === 'string' && entry.trim().length > 0)
      .map((entry) => entry.trim())
    : [];

  return {
    status: payloadRecord.status,
    ...(payloadRecord.document_id !== undefined
      ? { document_id: toStringOrNull(payloadRecord.document_id) }
      : {}),
    ...(payloadRecord.filename !== undefined
      ? { filename: toStringOrNull(payloadRecord.filename) }
      : {}),
    conversion_source: conversionSource,
    saved_to_provider: payloadRecord.saved_to_provider,
    provider: toStringOrNull(payloadRecord.provider),
    provider_file_id: toStringOrNull(payloadRecord.provider_file_id),
    warnings: rawWarnings,
    file: parsedFile,
    job_id: resolvedJobId,
    job: parsedJob,
  };
};

export const buildDocumentListSearchParams = (
  query: DocumentListQuery
): URLSearchParams => {
  const queryParams = new URLSearchParams({
    page: String(query.page + 1),
    page_size: String(query.pageSize),
  });
  if (query.sortBy) queryParams.set('sort_by', query.sortBy);
  if (query.sortOrder) queryParams.set('sort_order', query.sortOrder);
  if (query.search) queryParams.set('search', query.search);
  query.embeddingStatus?.forEach((status) => queryParams.append('embedding_status', status));
  if (query.dateFrom) queryParams.set('date_from', query.dateFrom.toISOString());
  if (query.dateTo) queryParams.set('date_to', query.dateTo.toISOString());
  if (query.minVectorCount !== undefined) {
    queryParams.set('min_vector_count', String(query.minVectorCount));
  }
  if (query.maxVectorCount !== undefined) {
    queryParams.set('max_vector_count', String(query.maxVectorCount));
  }
  return queryParams;
};

export const fetchDocumentList = async (
  query: DocumentListQuery,
  options?: RequestInit
): Promise<DocumentListData> => {
  const queryParams = buildDocumentListSearchParams(query);
  const response = await fetchApi<DocumentListResponse>(
    `/documents?${queryParams.toString()}`,
    options
  );
  return normalizeDocumentListResponse(response);
};

const fetchPdfExtractionHealth = async (): Promise<PdfExtractionHealthStatus> => {
  const response = await fetch(`${API_BASE_URL}/documents/pdf-extraction-health`, {
    credentials: 'include', // Include httpOnly cookies for authentication
  });
  if (!response.ok) {
    throw new Error('Failed to fetch PDF extraction service health');
  }

  const data = (await response.json()) as PdfExtractionHealthStatus;
  return {
    status: (data?.status as PdfExtractionHealthStatus['status']) ?? 'unknown',
    service_url: data?.service_url ?? '',
    last_checked: data?.last_checked,
    response_code: data?.response_code,
    details: data?.details ?? null,
    deep_details: data?.deep_details ?? null,
    deep_response_code: data?.deep_response_code,
    worker_state: data?.worker_state,
    worker_available: data?.worker_available,
    wake_required: data?.wake_required,
    status_details: data?.status_details ?? null,
    status_response_code: data?.status_response_code,
    status_error: data?.status_error,
    error: data?.error,
  };
};

export const wakePdfExtractionWorker = async (): Promise<PdfExtractionWakeResponse> => {
  const response = await fetch(`${API_BASE_URL}/documents/pdf-extraction-wake`, {
    method: 'POST',
    credentials: 'include',
  });

  if (!response.ok) {
    let message = 'Failed to wake PDF extraction worker';
    try {
      const payload = await response.json();
      const detail = payload?.detail;
      if (typeof detail === 'string') {
        message = detail;
      } else if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
        message = detail.message;
      }
    } catch {
      // Keep default message
    }
    throw new Error(message);
  }

  const data = (await response.json()) as PdfExtractionWakeResponse;
  return data;
};

export const usePdfExtractionHealth = (
  options?: Omit<
    UseQueryOptions<PdfExtractionHealthStatus, Error, PdfExtractionHealthStatus, QueryKey>,
    'queryKey' | 'queryFn'
  >
) =>
  useQuery<PdfExtractionHealthStatus>({
    queryKey: ['pdf-extraction-health'],
    queryFn: fetchPdfExtractionHealth,
    refetchInterval: 60_000,
    retry: false,
    ...options,
  });

export const fetchPdfJobs = async (
  params: {
    status?: PdfJobStatus[];
    documentId?: string;
    windowDays?: number;
    limit?: number;
    offset?: number;
  } = {},
  options?: RequestInit,
): Promise<PdfJobListResponse> => {
  const query = new URLSearchParams();
  (params.status ?? []).forEach((statusValue) => query.append('status', statusValue));
  if (params.documentId) query.set('document_id', params.documentId);
  if (params.windowDays) query.set('window_days', String(params.windowDays));
  if (params.limit) query.set('limit', String(params.limit));
  if (params.offset) query.set('offset', String(params.offset));
  const suffix = query.toString() ? `?${query.toString()}` : '';
  return fetchApi<PdfJobListResponse>(`/pdf-jobs${suffix}`, options);
};

/**
 * Query active PDF jobs for `documentId` using server-side `document_id` filtering and
 * paginate across pages using the configured `PDF_JOB_LIMIT` page size.
 */
export const fetchActivePdfJobsForDocument = async (
  documentId: string,
  options?: {
    pageSize?: number;
    signal?: AbortSignal;
  },
): Promise<PdfProcessingJob[]> => {
  const pageSize = options?.pageSize ?? PDF_JOB_LIMIT;
  const matched: PdfProcessingJob[] = [];
  let offset = 0;
  let hasMore = true;

  while (hasMore) {
    const page = await fetchPdfJobs(
      {
        status: [...ACTIVE_PDF_JOB_STATUSES],
        documentId,
        limit: pageSize,
        offset,
      },
      options?.signal ? { signal: options.signal } : undefined,
    );
    for (const job of page.jobs) {
      if (job.document_id === documentId) {
        matched.push(job);
      }
    }
    offset += page.jobs.length;
    hasMore = page.jobs.length > 0 && offset < page.total;
  }

  return matched;
};

export const fetchPdfJob = async (
  jobId: string,
  options?: RequestInit,
): Promise<PdfProcessingJob> => {
  return fetchApi<PdfProcessingJob>(`/pdf-jobs/${encodeURIComponent(jobId)}`, options);
};

export const cancelPdfJob = async (jobId: string): Promise<CancelPdfJobResponse> => {
  return fetchApi<CancelPdfJobResponse>(`/pdf-jobs/${jobId}/cancel`, { method: 'POST' });
};

export type ResumePdfJobResult =
  | { kind: 'resumed'; job: PdfProcessingJob }
  | { kind: 'unauthorized'; message: string }
  | { kind: 'conflict'; message: string }
  | { kind: 'not_found'; message: string }
  | { kind: 'import_disabled'; message: string }
  | { kind: 'transient_error'; status: number | null; message: string };

/**
 * Invoke `POST /api/weaviate/pdf-jobs/{job_id}/resume` without triggering global 401
 * session-redirect side effects so background visible-tab auto-resume handles auth/backoff cleanly.
 */
export const resumePdfJob = async (
  jobId: string,
  options?: { signal?: AbortSignal },
): Promise<ResumePdfJobResult> => {
  const url = `${API_BASE_URL}/pdf-jobs/${encodeURIComponent(jobId)}/resume`;
  try {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'include',
      signal: options?.signal,
    });
    let payload: Record<string, unknown> | null = null;
    try {
      payload = (await response.json()) as Record<string, unknown> | null;
    } catch (jsonError) {
      if (
        options?.signal?.aborted
        || (typeof jsonError === 'object' && jsonError !== null && 'name' in jsonError && jsonError.name === 'AbortError')
      ) {
        throw jsonError;
      }
      payload = null;
    }
    const rawDetail = payload?.detail;
    const detailObject =
      rawDetail && typeof rawDetail === 'object' && !Array.isArray(rawDetail)
        ? (rawDetail as Record<string, unknown>)
        : null;
    const detailMessage =
      typeof rawDetail === 'string'
        ? rawDetail
        : typeof detailObject?.message === 'string'
          ? detailObject.message
          : typeof payload?.message === 'string'
            ? payload.message
            : `HTTP ${response.status}`;

    if (response.ok && payload && typeof payload.job_id === 'string') {
      return { kind: 'resumed', job: payload as unknown as PdfProcessingJob };
    }
    if (response.status === 401) {
      return { kind: 'unauthorized', message: detailMessage };
    }
    if (response.status === 409) {
      return { kind: 'conflict', message: detailMessage };
    }
    if (response.status === 404) {
      return { kind: 'not_found', message: detailMessage };
    }
    if (response.status === 503 && detailObject?.error === 'document_source_import_disabled') {
      return { kind: 'import_disabled', message: detailMessage };
    }
    return {
      kind: 'transient_error',
      status: response.status,
      message: detailMessage,
    };
  } catch (error) {
    if (
      options?.signal?.aborted
      || (typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError')
    ) {
      throw error;
    }
    return {
      kind: 'transient_error',
      status: null,
      message: error instanceof Error ? error.message : 'Failed to resume supplement wait',
    };
  }
};

export const usePdfJobs = (
  params: {
    status?: PdfJobStatus[];
    windowDays?: number;
    limit?: number;
    offset?: number;
  } = {},
  options?: UseQueryOptions<PdfJobListResponse>
) =>
  useQuery<PdfJobListResponse>({
    queryKey: ['pdf-jobs', params],
    queryFn: () => fetchPdfJobs(params),
    refetchInterval: 15_000,
    ...options,
  });

export const useCancelPdfJob = (
  options?: UseMutationOptions<CancelPdfJobResponse, Error, string>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (jobId: string) => cancelPdfJob(jobId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['pdf-jobs'] });
      queryClient.invalidateQueries({ queryKey: ['documents'] });
    },
    ...options,
  });
};

export const fetchDocumentDetail = async (id: string): Promise<DocumentDetailData> => {
  const payload = await fetchApi<DocumentDetailResponse>(`/documents/${id}`);
  return normalizeDocumentDetailResponse(payload);
};

export const useDocument = (
  id: string,
  options?: Omit<UseQueryOptions<DocumentDetailData, Error, DocumentDetailData, QueryKey>, 'queryKey' | 'queryFn'>
) => {
  return useQuery({
    queryKey: ['document', id],
    queryFn: () => fetchDocumentDetail(id),
    enabled: !!id,
    ...options,
  });
};

export const useDocumentChunks = (
  documentId: string,
  page: number = 1,
  pageSize: number = 20,
  options?: UseQueryOptions<{
    chunks: DocumentChunk[];
    totalCount: number;
  }>
) => {
  return useQuery({
    queryKey: ['documentChunks', documentId, page, pageSize],
    queryFn: () =>
      fetchApi<{ chunks: DocumentChunk[]; totalCount: number }>(
        `/documents/${documentId}/chunks?page=${page}&pageSize=${pageSize}`
      ),
    enabled: !!documentId,
    ...options,
  });
};

export const useWeaviateSettings = (
  options?: UseQueryOptions<SettingsResponse>
) => {
  return useQuery({
    queryKey: ['weaviateSettings'],
    queryFn: () => fetchApi<SettingsResponse>('/settings'),
    ...options,
  });
};

// Mutation hooks
export const useDeleteDocument = (
  options?: UseMutationOptions<OperationResult, Error, string>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      fetchApi<OperationResult>(`/documents/${id}`, {
        method: 'DELETE',
      }),
    onSuccess: (_, id) => {
      queryClient.invalidateQueries({ queryKey: ['documents'] });
      queryClient.removeQueries({ queryKey: ['document', id] });
    },
    ...options,
  });
};

export const useReembedDocument = (
  options?: UseMutationOptions<OperationResult, Error, string>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      fetchApi<OperationResult>(`/documents/${id}/reembed`, {
        method: 'POST',
      }),
    onSuccess: (_data, id) => {
      queryClient.invalidateQueries({ queryKey: ['documents'] });
      queryClient.invalidateQueries({ queryKey: ['document', id] });
    },
    ...options,
  });
};

export const useUpdateEmbeddingSettings = (
  options?: UseMutationOptions<void, Error, EmbeddingConfiguration>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (config: EmbeddingConfiguration) =>
      fetchApi<void>('/settings/embedding', {
        method: 'PUT',
        body: JSON.stringify(config),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['weaviateSettings'] });
    },
    ...options,
  });
};

export const useUpdateWeaviateSettings = (
  options?: UseMutationOptions<void, Error, WeaviateSettings>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (settings: WeaviateSettings) =>
      fetchApi<void>('/settings/database', {
        method: 'PUT',
        body: JSON.stringify(settings),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['weaviateSettings'] });
    },
    ...options,
  });
};

export const useUpdateChunkingStrategy = (
  options?: UseMutationOptions<void, Error, ChunkingStrategy>
) => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (strategy: ChunkingStrategy) =>
      fetchApi<void>('/settings/chunking', {
        method: 'PUT',
        body: JSON.stringify(strategy),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['weaviateSettings'] });
    },
    ...options,
  });
};

// Health check
export const useWeaviateHealth = (
  options?: UseQueryOptions<{ status: string; message: string }>
) => {
  return useQuery({
    queryKey: ['weaviateHealth'],
    queryFn: () =>
      fetchApi<{ status: string; message: string }>('/health'),
    refetchInterval: 30000, // Check every 30 seconds
    ...options,
  });
};

type DocumentsListInvalidatedListener = () => void;
const documentsListInvalidatedListeners = new Set<DocumentsListInvalidatedListener>();
let documentsListRefreshHandledInDispatch = false;

/** Subscribe active Library views so delayed file mutations refresh remounted pages too. */
export function subscribeDocumentsListInvalidated(
  listener: DocumentsListInvalidatedListener,
): () => void {
  documentsListInvalidatedListeners.add(listener);
  return () => {
    documentsListInvalidatedListeners.delete(listener);
  };
}

/** Mark the active dispatch as already handled by a mounted Library page's direct callback. */
export function markDocumentsListRefreshHandled(): void {
  documentsListRefreshHandledInDispatch = true;
}

/**
 * Run a direct Library refresh callback when available and fall back to notifying any
 * currently mounted Library subscriber (for example, a remounted DocumentsPage after
 * an in-flight DELETE finishes) without double-fetching when the direct callback handled it.
 */
export function dispatchDocumentsListInvalidated(runDirectCallback?: () => void): void {
  const previousHandled = documentsListRefreshHandledInDispatch;
  documentsListRefreshHandledInDispatch = false;
  try {
    runDirectCallback?.();
    if (!documentsListRefreshHandledInDispatch) {
      for (const listener of Array.from(documentsListInvalidatedListeners)) {
        listener();
      }
    }
  } finally {
    documentsListRefreshHandledInDispatch = previousHandled;
  }
}

const DOCUMENT_REFERENCE_CHANNEL_NAME = 'ai-curation:document-reference';
const DOCUMENT_REFERENCE_TAB_ID =
  typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `tab-${Date.now()}-${Math.random().toString(36).slice(2)}`;

interface DocumentReferenceChangedBroadcast {
  type: 'document-reference-changed';
  documentId: string;
  senderId?: string;
}

/** Notify other open browser tabs that a document's literature reference link changed. */
export function broadcastDocumentReferenceChanged(documentId: string): void {
  if (!documentId || typeof BroadcastChannel === 'undefined') {
    return;
  }
  try {
    const channel = new BroadcastChannel(DOCUMENT_REFERENCE_CHANNEL_NAME);
    const payload: DocumentReferenceChangedBroadcast = {
      type: 'document-reference-changed',
      documentId,
      senderId: DOCUMENT_REFERENCE_TAB_ID,
    };
    channel.postMessage(payload);
    channel.close();
  } catch {
    // Ignore environments where BroadcastChannel is unavailable or restricted.
  }
}

/** Subscribe to document-reference link changes broadcast from other browser tabs. */
export function subscribeDocumentReferenceChanged(
  listener: (documentId: string) => void,
): () => void {
  if (typeof BroadcastChannel === 'undefined') {
    return () => {};
  }
  let channel: BroadcastChannel;
  try {
    channel = new BroadcastChannel(DOCUMENT_REFERENCE_CHANNEL_NAME);
  } catch {
    return () => {};
  }
  const handleMessage = (event: MessageEvent<unknown>) => {
    const data = event.data as Partial<DocumentReferenceChangedBroadcast> | null;
    if (
      data
      && data.type === 'document-reference-changed'
      && typeof data.documentId === 'string'
      && data.documentId.length > 0
      && data.senderId !== DOCUMENT_REFERENCE_TAB_ID
    ) {
      listener(data.documentId);
    }
  };
  channel.addEventListener('message', handleMessage);
  return () => {
    channel.removeEventListener('message', handleMessage);
    channel.close();
  };
}
