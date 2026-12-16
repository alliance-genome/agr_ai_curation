export interface ReferenceBatchLimitResult {
  included: string[];
  omitted: string[];
  exceeded: boolean;
}

/**
 * Parse `reference` query parameter(s) supporting single, repeated, and
 * comma/newline-separated values, trimming whitespace and deduplicating
 * case-insensitively while preserving order.
 */
export function parseReferenceQueryParams(search: string | URLSearchParams): string[] {
  const params = typeof search === 'string' ? new URLSearchParams(search) : search;
  const rawValues = params.getAll('reference');
  const seen = new Set<string>();
  const references: string[] = [];

  for (const rawValue of rawValues) {
    for (const piece of rawValue.split(/[,\n\r]+/)) {
      const trimmed = piece.trim();
      if (!trimmed) {
        continue;
      }
      const key = trimmed.toUpperCase();
      if (seen.has(key)) {
        continue;
      }
      seen.add(key);
      references.push(trimmed);
    }
  }

  return references;
}

export function buildAddLiteratureReferenceUrl(references: readonly string[]): string {
  if (references.length === 0) {
    return '/weaviate/add-literature';
  }
  const params = new URLSearchParams();
  for (const reference of references) {
    params.append('reference', reference);
  }
  return `/weaviate/add-literature?${params.toString()}`;
}

export function applyBatchLimitToReferences(
  references: readonly string[],
  batchLimit: number | null | undefined,
): ReferenceBatchLimitResult {
  if (typeof batchLimit === 'number' && Number.isInteger(batchLimit) && batchLimit > 0 && references.length > batchLimit) {
    return {
      included: references.slice(0, batchLimit),
      omitted: references.slice(batchLimit),
      exceeded: true,
    };
  }

  return {
    included: [...references],
    omitted: [],
    exceeded: false,
  };
}

export function formatBatchLimitWarning(
  totalCount: number,
  batchLimit: number,
  omitted: readonly string[],
): string {
  const previewLimit = 5;
  const omittedSummary = omitted.length <= previewLimit
    ? omitted.join(', ')
    : `${omitted.slice(0, previewLimit).join(', ')} (+${omitted.length - previewLimit} more)`;
  return `Received ${totalCount} references from the link, which exceeds the batch limit of ${batchLimit}. Loaded the first ${batchLimit} for resolution; skipped ${omitted.length}: ${omittedSummary}.`;
}
