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

export function formatPendingSupplementNames(
  items: readonly PendingSupplement[],
  maxShown: number = 2,
): string {
  if (items.length === 0) {
    return ''
  }
  const names = items.map(pendingSupplementName)
  if (names.length <= maxShown) {
    return names.join(', ')
  }
  const shown = names.slice(0, maxShown).join(', ')
  const remaining = names.length - maxShown
  return `${shown}, and ${remaining} more`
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
    ? `1 supplement was pending during extraction and was not read (${names})`
    : `${count} supplements were pending during extraction and were not read (${names})`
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
    const names = formatPendingSupplementNames(livePending, 3)
    const pauseHint = livePending.some((item) => item.state === 'paused')
      ? ' Resume the wait in PDF Jobs to finish adding them.'
      : ''
    const liveMessage = `${count} ${noun} ${verb} on this paper and ${count === 1 ? 'has' : 'have'} not been read yet (${names}).${pauseHint}`
    if (hasExtraction) {
      const liveNames = new Set(
        livePending
          .map((item) => item.display_name?.trim())
          .filter((name): name is string => Boolean(name)),
      )
      const finishedSinceExtraction = extractionPending.filter((item) => {
        const name = item.display_name?.trim()
        return Boolean(name) && !liveNames.has(name!)
      })
      if (finishedSinceExtraction.length > 0) {
        const finishedCount = finishedSinceExtraction.length
        const finishedNoun = finishedCount === 1 ? 'supplement' : 'supplements'
        const finishedNames = formatPendingSupplementNames(finishedSinceExtraction, 3)
        return `${liveMessage} ${finishedCount} other ${finishedNoun} finished after extraction and ${finishedCount === 1 ? 'was' : 'were'} not read (${finishedNames}).`
      }
    }
    return liveMessage
  }
  const count = extractionPending.length
  const noun = count === 1 ? 'supplement' : 'supplements'
  const names = formatPendingSupplementNames(extractionPending, 3)
  return count === 1
    ? `1 ${noun} was still pending when extraction ran and was not read (${names}). Re-run extraction if you want it included.`
    : `${count} ${noun} were still pending when extraction ran and were not read (${names}). Re-run extraction if you want them included.`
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
    display_name: displayName,
    state,
    pause_reason: pauseReason,
  }
}

export function extractPendingSupplementsFromExtractionResults(
  extractionResults: ReadonlyArray<{ metadata?: Record<string, unknown> | null }> | null | undefined,
): PendingSupplement[] {
  if (!extractionResults || extractionResults.length === 0) {
    return []
  }
  const named: PendingSupplement[] = []
  const seenNamed = new Set<string>()
  const unnamedMaxByKey = new Map<string, { state: PendingSupplementState; pause_reason: PendingSupplementPauseReason | null; count: number }>()

  for (const result of extractionResults) {
    const rawList = result.metadata?.[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY]
    if (!Array.isArray(rawList)) {
      continue
    }
    const unnamedInResult = new Map<string, { state: PendingSupplementState; pause_reason: PendingSupplementPauseReason | null; count: number }>()
    for (const rawEntry of rawList) {
      const parsed = parseMetadataPendingEntry(rawEntry)
      if (!parsed) {
        continue
      }
      if (parsed.display_name !== null) {
        if (!seenNamed.has(parsed.display_name)) {
          seenNamed.add(parsed.display_name)
          named.push(parsed)
        }
      } else {
        const key = `${parsed.state}:${parsed.pause_reason ?? ''}`
        const existing = unnamedInResult.get(key)
        if (existing) {
          existing.count += 1
        } else {
          unnamedInResult.set(key, {
            state: parsed.state,
            pause_reason: parsed.pause_reason,
            count: 1,
          })
        }
      }
    }
    for (const [key, entry] of unnamedInResult.entries()) {
      const prev = unnamedMaxByKey.get(key)
      if (!prev || entry.count > prev.count) {
        unnamedMaxByKey.set(key, entry)
      }
    }
  }

  for (const entry of unnamedMaxByKey.values()) {
    for (let i = 0; i < entry.count; i += 1) {
      named.push({
        display_name: null,
        state: entry.state,
        pause_reason: entry.pause_reason,
      })
    }
  }
  return named
}
