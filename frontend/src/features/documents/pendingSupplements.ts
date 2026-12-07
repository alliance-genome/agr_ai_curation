import {
  UNNAMED_FILE_LABEL,
  type PendingSupplement,
  type PendingSupplementPauseReason,
  type PendingSupplementState,
} from '@/components/pdfViewer/viewerFiles'

export const PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY = 'pending_supplements_at_extraction'

const VALID_STATES: ReadonlySet<string> = new Set<PendingSupplementState>([
  'queued',
  'waiting',
  'adding',
  'paused',
])
const VALID_PAUSE_REASONS: ReadonlySet<string> = new Set<PendingSupplementPauseReason>([
  'auth_expired',
  'backend_restart',
])

export function pendingSupplementName(item: Pick<PendingSupplement, 'display_name'>): string {
  const trimmed = item.display_name?.trim()
  return trimmed ? trimmed : UNNAMED_FILE_LABEL
}

export function pendingSupplementStateLabel(
  item: Pick<PendingSupplement, 'state' | 'pause_reason'>,
): string {
  switch (item.state) {
    case 'waiting':
      return 'Converting'
    case 'adding':
      return 'Adding'
    case 'queued':
      return 'Queued'
    case 'paused':
      return item.pause_reason === 'auth_expired'
        ? 'Paused (sign in to resume)'
        : 'Paused (resume to continue)'
  }
}

/**
 * Format the already-bounded per-paper pending supplement names without
 * introducing an arbitrary hardcoded truncation cap.
 */
export function formatPendingSupplementNames(
  items: readonly PendingSupplement[],
): string {
  if (items.length === 0) {
    return ''
  }
  return items.map(pendingSupplementName).join(', ')
}

export function formatPendingSupplementsCountLabel(
  items: readonly PendingSupplement[],
): string {
  return `${items.length} pending`
}

function pendingVerbPhrase(items: readonly PendingSupplement[]): string {
  const allPaused = items.length > 0 && items.every((item) => item.state === 'paused')
  if (allPaused) {
    return items.length === 1 ? 'is paused' : 'are paused'
  }
  const allAdding = items.length > 0 && items.every((item) => item.state === 'adding')
  if (allAdding) {
    return items.length === 1 ? 'is still being added' : 'are still being added'
  }
  const allConverting = items.length > 0 && items.every((item) => item.state === 'waiting')
  if (allConverting) {
    return items.length === 1 ? 'is still converting' : 'are still converting'
  }
  return items.length === 1 ? 'is still pending' : 'are still pending'
}

function distinctHistoricalPendingSupplements(
  livePending: readonly PendingSupplement[],
  extractionPending: readonly PendingSupplement[],
): PendingSupplement[] {
  if (extractionPending.length === 0) {
    return []
  }
  if (livePending.length === 0) {
    return [...extractionPending]
  }
  const liveKeys = new Set(
    livePending
      .map((item) => item.pending_key?.trim())
      .filter((key): key is string => Boolean(key)),
  )
  const liveNames = new Set(
    livePending
      .map((item) => item.display_name?.trim())
      .filter((name): name is string => Boolean(name)),
  )
  return extractionPending.filter((item) => {
    const key = item.pending_key?.trim()
    if (key) {
      return !liveKeys.has(key)
    }
    const name = item.display_name?.trim()
    return Boolean(name) && !liveNames.has(name!)
  })
}

export function formatFlowPendingSupplementsWarning(
  items: readonly PendingSupplement[],
): string {
  const count = items.length
  const noun = count === 1 ? 'supplement' : 'supplements'
  const verb = pendingVerbPhrase(items)
  const names = formatPendingSupplementNames(items)
  return `${count} ${noun} ${verb} and will not be included in this flow run (${names}).`
}

export function formatBatchSetupPendingSupplementsWarning(
  items: readonly PendingSupplement[],
): string {
  const count = items.length
  const noun = count === 1 ? 'supplement' : 'supplements'
  const verb = pendingVerbPhrase(items)
  const names = formatPendingSupplementNames(items)
  return `${count} ${noun} ${verb} — not included in this run (${names}).`
}

export function formatBatchRunPendingSupplementsNote(
  items: readonly PendingSupplement[],
  mode: 'live' | 'at_extraction',
): string {
  const count = items.length
  const noun = count === 1 ? 'supplement' : 'supplements'
  const names = formatPendingSupplementNames(items)
  if (mode === 'live') {
    const verb = pendingVerbPhrase(items)
    return `${count} ${noun} ${verb} (${names})`
  }
  return count === 1
    ? `1 supplement was pending for this extraction and was not read (${names})`
    : `${count} supplements were pending for this extraction and were not read (${names})`
}

export function formatBatchRunCombinedPendingSupplementsNote(
  livePending: readonly PendingSupplement[],
  extractionPending: readonly PendingSupplement[],
): string | null {
  const hasLive = livePending.length > 0
  const historicalOnly = distinctHistoricalPendingSupplements(livePending, extractionPending)
  if (!hasLive && historicalOnly.length === 0) {
    return null
  }
  if (!hasLive) {
    return formatBatchRunPendingSupplementsNote(historicalOnly, 'at_extraction')
  }
  const liveNote = formatBatchRunPendingSupplementsNote(livePending, 'live')
  if (historicalOnly.length === 0) {
    return liveNote
  }
  const historicalNote = formatBatchRunPendingSupplementsNote(historicalOnly, 'at_extraction')
  return `${liveNote}; ${historicalNote}`
}

export function formatCurationPendingSupplementsWarning(
  livePending: readonly PendingSupplement[],
  extractionPending: readonly PendingSupplement[],
): string | null {
  const hasLive = livePending.length > 0
  const hasExtraction = extractionPending.length > 0
  if (!hasLive && !hasExtraction) {
    return null
  }
  if (hasLive) {
    const count = livePending.length
    const noun = count === 1 ? 'supplement' : 'supplements'
    const verb = pendingVerbPhrase(livePending)
    const names = formatPendingSupplementNames(livePending)
    const pauseHint = livePending.some((item) => item.state === 'paused')
      ? ' Resume the wait in PDF Jobs to finish adding them.'
      : ''
    const liveMessage = `${count} ${noun} ${verb} on this paper and ${count === 1 ? 'has' : 'have'} not been read yet (${names}).${pauseHint}`
    const otherAtExtraction = distinctHistoricalPendingSupplements(livePending, extractionPending)
    if (otherAtExtraction.length > 0) {
      const otherCount = otherAtExtraction.length
      const otherNoun = otherCount === 1 ? 'supplement' : 'supplements'
      const otherNames = formatPendingSupplementNames(otherAtExtraction)
      return `${liveMessage} ${otherCount} other ${otherNoun} ${otherCount === 1 ? 'was' : 'were'} pending for this extraction and ${otherCount === 1 ? 'was' : 'were'} not read (${otherNames}).`
    }
    return liveMessage
  }
  const count = extractionPending.length
  const noun = count === 1 ? 'supplement' : 'supplements'
  const names = formatPendingSupplementNames(extractionPending)
  return count === 1
    ? `1 ${noun} was pending for this extraction and was not read (${names}). Re-run extraction if you want it included.`
    : `${count} ${noun} were pending for this extraction and were not read (${names}). Re-run extraction if you want them included.`
}

export function formatCurationHeaderPendingLabel(
  livePending: readonly PendingSupplement[],
  extractionPending: readonly PendingSupplement[],
): string | null {
  if (livePending.length > 0) {
    const n = livePending.length
    return `${n} ${n === 1 ? 'supplement' : 'supplements'} pending`
  }
  if (extractionPending.length > 0) {
    const n = extractionPending.length
    return `${n} ${n === 1 ? 'supplement' : 'supplements'} unread at extraction`
  }
  return null
}

function parseMetadataPendingEntry(raw: unknown): PendingSupplement | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null
  }
  const record = raw as Record<string, unknown>
  if (typeof record.state !== 'string' || !VALID_STATES.has(record.state)) {
    return null
  }
  const pendingKey = typeof record.pending_key === 'string'
    ? (record.pending_key.trim() || null)
    : null
  const displayName = typeof record.display_name === 'string'
    ? (record.display_name.trim() || null)
    : null
  const state = record.state as PendingSupplementState
  const pauseReason =
    state === 'paused'
    && typeof record.pause_reason === 'string'
    && VALID_PAUSE_REASONS.has(record.pause_reason)
      ? (record.pause_reason as PendingSupplementPauseReason)
      : null
  return {
    ...(pendingKey !== null ? { pending_key: pendingKey } : {}),
    display_name: displayName,
    state,
    pause_reason: pauseReason,
  }
}

export function extractPendingSupplementsFromExtractionResults(
  extractionResults: ReadonlyArray<{
    metadata?: Record<string, unknown> | null
    files_read?: ReadonlyArray<{ role?: string | null; file_name?: string | null }> | null
  }> | null | undefined,
): PendingSupplement[] {
  if (!extractionResults || extractionResults.length === 0) {
    return []
  }
  const ordered: PendingSupplement[] = []
  const indexByKey = new Map<string, number>()
  const legacySeenNamed = new Set<string>()
  const legacyUnnamedMaxByKey = new Map<
    string,
    { state: PendingSupplementState; pause_reason: PendingSupplementPauseReason | null; count: number }
  >()
  const readSupplementNames = new Set<string>()

  for (const result of extractionResults) {
    if (Array.isArray(result.files_read)) {
      for (const fileEntry of result.files_read) {
        if (fileEntry?.role === 'supplement' && typeof fileEntry.file_name === 'string') {
          const trimmed = fileEntry.file_name.trim()
          if (trimmed) {
            readSupplementNames.add(trimmed)
          }
        }
      }
    }
    const rawList = result.metadata?.[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY]
    if (!Array.isArray(rawList)) {
      continue
    }
    const legacyUnnamedInResult = new Map<
      string,
      { state: PendingSupplementState; pause_reason: PendingSupplementPauseReason | null; count: number }
    >()
    for (const rawEntry of rawList) {
      const parsed = parseMetadataPendingEntry(rawEntry)
      if (!parsed) {
        continue
      }
      if (parsed.pending_key) {
        const existingIdx = indexByKey.get(parsed.pending_key)
        if (existingIdx === undefined) {
          indexByKey.set(parsed.pending_key, ordered.length)
          ordered.push(parsed)
        } else if (ordered[existingIdx]!.display_name === null && parsed.display_name !== null) {
          ordered[existingIdx] = { ...ordered[existingIdx]!, display_name: parsed.display_name }
        }
        continue
      }
      if (parsed.display_name !== null) {
        if (!legacySeenNamed.has(parsed.display_name)) {
          legacySeenNamed.add(parsed.display_name)
          ordered.push(parsed)
        }
      } else {
        const key = `${parsed.state}:${parsed.pause_reason ?? ''}`
        const existing = legacyUnnamedInResult.get(key)
        if (existing) {
          existing.count += 1
        } else {
          legacyUnnamedInResult.set(key, {
            state: parsed.state,
            pause_reason: parsed.pause_reason,
            count: 1,
          })
        }
      }
    }
    for (const [key, entry] of legacyUnnamedInResult.entries()) {
      const prev = legacyUnnamedMaxByKey.get(key)
      if (!prev || entry.count > prev.count) {
        legacyUnnamedMaxByKey.set(key, entry)
      }
    }
  }

  for (const entry of legacyUnnamedMaxByKey.values()) {
    for (let i = 0; i < entry.count; i += 1) {
      ordered.push({
        display_name: null,
        state: entry.state,
        pause_reason: entry.pause_reason,
      })
    }
  }

  if (readSupplementNames.size === 0) {
    return ordered
  }
  const nameCounts = new Map<string, number>()
  for (const item of ordered) {
    if (item.display_name) {
      nameCounts.set(item.display_name, (nameCounts.get(item.display_name) ?? 0) + 1)
    }
  }
  return ordered.filter(
    (item) => !(
      item.display_name
      && nameCounts.get(item.display_name) === 1
      && readSupplementNames.has(item.display_name)
    ),
  )
}
