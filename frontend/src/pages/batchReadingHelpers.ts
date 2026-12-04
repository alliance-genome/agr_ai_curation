import { UNNAMED_FILE_LABEL, type ViewerFile } from '@/components/pdfViewer/viewerFiles';
import type {
  BatchDocumentProvenance,
  BatchDocumentStatus,
  BatchFileRead,
} from '@/types/batch';

export const DEFAULT_BATCH_SKIP_REASON = 'No files selected';

export type BatchReadingShortcut = 'all' | 'main_only' | 'supplements_only';

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/**
 * Compute canonical ordered ready file IDs for a batch-wide Reading shortcut.
 * "Supplements only" clears papers with no supplements to [] without falling back to Main paper.
 */
export function selectFileIdsForShortcut(
  readyFiles: readonly ViewerFile[],
  shortcut: BatchReadingShortcut,
): string[] {
  switch (shortcut) {
    case 'all':
      return readyFiles.map((file) => file.file_id);
    case 'main_only':
      return readyFiles
        .filter((file) => file.role === 'main')
        .map((file) => file.file_id);
    case 'supplements_only':
      return readyFiles
        .filter((file) => file.role !== 'main')
        .map((file) => file.file_id);
  }
}

/**
 * Default a newly loaded paper to all ready files in canonical tab order,
 * or preserve an existing selection intersected with current ready files.
 */
export function reconcileSelectedFileIds(
  readyFiles: readonly ViewerFile[],
  currentSelectedIds: readonly string[] | undefined,
): string[] {
  if (currentSelectedIds === undefined) {
    return readyFiles.map((file) => file.file_id);
  }
  const selectedSet = new Set(currentSelectedIds);
  return readyFiles
    .filter((file) => selectedSet.has(file.file_id))
    .map((file) => file.file_id);
}

/**
 * Return the inline muted skip warning for a setup row when 0 files are selected.
 */
export function getSetupSkipWarning(
  readyFiles: readonly ViewerFile[],
  selectedFileIds: readonly string[],
  clearedBySupplementsOnly: boolean,
): string | null {
  if (selectedFileIds.length > 0) {
    return null;
  }
  const hasReadySupplements = readyFiles.some((file) => file.role !== 'main');
  if (!hasReadySupplements && clearedBySupplementsOnly) {
    return 'Will be skipped — no supplements';
  }
  return 'Will be skipped — no files selected';
}

/**
 * Format the Batch Setup run-count label shown beside Start Batch.
 */
export function formatRunCountSummary(runnableCount: number, totalCount: number): string {
  const skippedCount = Math.max(0, totalCount - runnableCount);
  return skippedCount > 0
    ? `Running ${runnableCount} of ${totalCount} (${skippedCount} skipped)`
    : `Running ${runnableCount} of ${totalCount}`;
}

/**
 * Format the compact expandable "Read:" summary for a completed or review-stopped row.
 */
export function formatFilesReadSummary(filesRead: readonly BatchFileRead[]): string {
  const mainCount = filesRead.filter((file) => file.role === 'main').length;
  const supplementCount = filesRead.filter((file) => file.role === 'supplement').length;
  const otherCount = filesRead.length - mainCount - supplementCount;

  const parts: string[] = [];
  if (mainCount > 0) {
    parts.push(mainCount === 1 ? 'Main paper' : `${mainCount} main files`);
  }
  if (supplementCount > 0) {
    parts.push(supplementCount === 1 ? '1 supplement' : `${supplementCount} supplements`);
  }
  if (otherCount > 0) {
    parts.push(otherCount === 1 ? '1 file' : `${otherCount} files`);
  }

  return `Read: ${parts.join(' + ')}`;
}

/**
 * Format one expanded file line under the "Read:" summary, marking removed files.
 */
export function formatFileReadItemLabel(
  file: Pick<BatchFileRead, 'file_name' | 'removed'>,
): string {
  const name = file.file_name.trim() || UNNAMED_FILE_LABEL;
  return file.removed === true ? `${name} (removed)` : name;
}

export function canShowFilesReadProvenance(status: BatchDocumentStatus): boolean {
  return (
    status === 'completed'
    || status === 'review_pending'
    || status === 'review_exhausted'
    || status === 'interrupted'
  );
}

export function parseOptionalSelectedFileIds(
  value: unknown,
  contextLabel: string,
): string[] | null | undefined {
  if (value === undefined || value === null) {
    return value;
  }
  if (!Array.isArray(value) || !value.every((entry) => typeof entry === 'string')) {
    throw new Error(`${contextLabel} has corrupted selected_file_ids`);
  }
  return value;
}

function isBatchFileRead(value: unknown): value is BatchFileRead {
  if (!isRecord(value)) {
    return false;
  }
  const optionalNullableString = (field: unknown) => (
    field === undefined || field === null || typeof field === 'string'
  );
  const optionalNullableBoolean = (field: unknown) => (
    field === undefined || field === null || typeof field === 'boolean'
  );
  return (
    typeof value.file_id === 'string'
    && value.file_id.length > 0
    && typeof value.file_name === 'string'
    && optionalNullableString(value.role)
    && optionalNullableString(value.converted_artifact_id)
    && optionalNullableString(value.converted_artifact_sha256)
    && optionalNullableBoolean(value.removed)
  );
}

export function parseOptionalFilesRead(
  value: unknown,
  contextLabel: string,
): BatchFileRead[] | null | undefined {
  if (value === undefined || value === null) {
    return value;
  }
  if (!Array.isArray(value) || !value.every(isBatchFileRead)) {
    throw new Error(`${contextLabel} has corrupted files_read`);
  }
  return value;
}

export function parseOptionalSkipReason(
  value: unknown,
  contextLabel: string,
): string | null | undefined {
  if (value === undefined || value === null) {
    return value;
  }
  if (typeof value !== 'string') {
    throw new Error(`${contextLabel} has corrupted skip_reason`);
  }
  return value;
}

export function parseDocumentProvenanceMap(
  value: unknown,
  eventType: string,
  allowedStatuses: readonly BatchDocumentStatus[],
): Record<string, BatchDocumentProvenance> | undefined {
  if (value === undefined) {
    return undefined;
  }
  if (!isRecord(value)) {
    throw new Error(`${eventType} event has corrupted document_provenance`);
  }
  const parsed: Record<string, BatchDocumentProvenance> = {};
  for (const [documentId, rawEntry] of Object.entries(value)) {
    if (!isRecord(rawEntry)) {
      throw new Error(`${eventType} event has corrupted document_provenance for ${documentId}`);
    }
    if (typeof rawEntry.status !== 'string' || !allowedStatuses.includes(rawEntry.status as BatchDocumentStatus)) {
      throw new Error(`${eventType} event has corrupted document_provenance status for ${documentId}`);
    }
    const context = `${eventType} document_provenance for ${documentId}`;
    const entry: BatchDocumentProvenance = {
      status: rawEntry.status as BatchDocumentStatus,
    };
    if (Object.prototype.hasOwnProperty.call(rawEntry, 'selected_file_ids')) {
      entry.selected_file_ids = parseOptionalSelectedFileIds(rawEntry.selected_file_ids, context) ?? null;
    }
    if (Object.prototype.hasOwnProperty.call(rawEntry, 'files_read')) {
      entry.files_read = parseOptionalFilesRead(rawEntry.files_read, context) ?? null;
    }
    if (Object.prototype.hasOwnProperty.call(rawEntry, 'skip_reason')) {
      entry.skip_reason = parseOptionalSkipReason(rawEntry.skip_reason, context) ?? null;
    }
    parsed[documentId] = entry;
  }
  return parsed;
}
