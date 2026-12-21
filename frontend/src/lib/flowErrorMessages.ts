function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function formatValidationFieldPath(loc: unknown): string {
  if (!Array.isArray(loc)) return ''
  const parts = loc[0] === 'body' ? loc.slice(1) : loc
  return parts.reduce<string>((path, part) => {
    if (typeof part === 'number') return `${path}[${part}]`
    if (typeof part !== 'string' || !part) return path
    return path ? `${path}.${part}` : part
  }, '')
}

function formatValidationDetailEntry(entry: unknown): string | null {
  if (typeof entry === 'string') {
    const trimmed = entry.trim()
    return trimmed || null
  }
  if (!isRecord(entry)) return null
  const message =
    (typeof entry.msg === 'string' && entry.msg.trim()) ||
    (typeof entry.message === 'string' && entry.message.trim()) ||
    ''
  if (!message) return null
  const path = formatValidationFieldPath(entry.loc)
  return path ? `${path}: ${message}` : message
}

function formatErrorFinding(finding: unknown): string | null {
  if (!isRecord(finding) || finding.severity !== 'error') return null
  const message = typeof finding.message === 'string' ? finding.message.trim() : ''
  if (!message) return null
  const fixHint = typeof finding.fix_hint === 'string' ? finding.fix_hint.trim() : ''
  return fixHint ? `${message} ${fixHint}` : message
}

function extractCanonicalFlowErrorDetails(payload: unknown): {
  kind: 'findings' | 'validation' | 'message' | 'none'
  messages: string[]
} {
  if (!isRecord(payload)) {
    return { kind: 'none', messages: [] }
  }
  const { detail } = payload
  if (typeof detail === 'string') {
    const trimmed = detail.trim()
    return trimmed ? { kind: 'message', messages: [trimmed] } : { kind: 'none', messages: [] }
  }
  if (Array.isArray(detail)) {
    const messages = detail
      .map(formatValidationDetailEntry)
      .filter((message): message is string => message !== null)
    return messages.length > 0 ? { kind: 'validation', messages } : { kind: 'none', messages: [] }
  }
  if (isRecord(detail)) {
    if (Array.isArray(detail.findings)) {
      // Only severity === 'error' findings are surfaced; flow_execution_revision_findings
      // emits error findings only, and flow authoring 422s reject only on error findings.
      const errorFindings = detail.findings
        .map(formatErrorFinding)
        .filter((message): message is string => message !== null)
      if (errorFindings.length > 0) {
        return { kind: 'findings', messages: errorFindings }
      }
    }
    if (typeof detail.message === 'string') {
      const trimmed = detail.message.trim()
      if (trimmed) {
        return { kind: 'message', messages: [trimmed] }
      }
    }
  }
  return { kind: 'none', messages: [] }
}

/** Extract all canonical error messages from a flow or batch API error payload. */
export function extractFlowApiErrorMessages(payload: unknown, fallback: string): string[] {
  const { messages } = extractCanonicalFlowErrorDetails(payload)
  return messages.length > 0 ? messages : [fallback]
}

/** Extract a single error message for Agent Studio callers (first error finding, joined validation details). */
export function extractFlowApiErrorMessage(payload: unknown, fallback: string): string {
  const { kind, messages } = extractCanonicalFlowErrorDetails(payload)
  if (messages.length === 0) return fallback
  if (kind === 'validation') return messages.join('; ')
  return messages[0]
}
