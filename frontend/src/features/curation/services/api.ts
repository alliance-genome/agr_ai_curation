export const RESULT_QUOTES_REMOVED_FILE_ERROR_CODE = 'result_quotes_removed_file' as const

function refusalCode(detail: Record<string, unknown>): string | null {
  if (typeof detail.error === 'string' && detail.error) {
    return detail.error
  }
  return typeof detail.code === 'string' && detail.code ? detail.code : null
}

function extractValidationErrors(detail: Record<string, unknown>): string[] {
  const { validation_errors: rawValidationErrors } = detail
  if (!Array.isArray(rawValidationErrors)) {
    return []
  }

  return rawValidationErrors
    .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    .map((item) => item.trim())
}

function extractBlockerMessages(detail: Record<string, unknown>): string[] {
  const { blockers: rawBlockers } = detail
  if (!Array.isArray(rawBlockers)) {
    return []
  }

  const messages: string[] = []
  for (const item of rawBlockers) {
    if (typeof item === 'string' && item.trim().length > 0) {
      messages.push(item.trim())
      continue
    }
    if (item && typeof item === 'object' && !Array.isArray(item)) {
      const blockerMessage = (item as Record<string, unknown>).message
      if (typeof blockerMessage === 'string' && blockerMessage.trim().length > 0) {
        messages.push(blockerMessage.trim())
      }
    }
  }
  return messages
}

function extractCurationApiErrorFromPayload(payload: unknown): string {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return 'Request failed'
  }

  const { detail, message } = payload as Record<string, unknown>
  if (typeof detail === 'string' && detail) {
    return detail
  }
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    const refusal = detail as Record<string, unknown>
    if (refusalCode(refusal) && typeof refusal.message === 'string' && refusal.message) {
      return refusal.message
    }
    if (Array.isArray(refusal.validation_errors)) {
      if (typeof refusal.message === 'string' && refusal.message.trim()) {
        return refusal.message.trim()
      }
      const validationErrors = extractValidationErrors(refusal)
      if (validationErrors.length > 0) {
        return validationErrors[0]
      }
    }
    if (Array.isArray(refusal.blockers)) {
      if (typeof refusal.message === 'string' && refusal.message.trim()) {
        return refusal.message.trim()
      }
      const blockerMessages = extractBlockerMessages(refusal)
      if (blockerMessages.length > 0) {
        return blockerMessages[0]
      }
    }
    const { findings } = refusal
    if (Array.isArray(findings)) {
      const finding = findings.find((item) => (
        item
        && typeof item === 'object'
        && !Array.isArray(item)
        && (item as Record<string, unknown>).severity === 'error'
        && typeof (item as Record<string, unknown>).message === 'string'
      )) ?? findings.find((item) => (
        item
        && typeof item === 'object'
        && !Array.isArray(item)
        && typeof (item as Record<string, unknown>).message === 'string'
      ))
      if (finding && typeof finding === 'object' && !Array.isArray(finding)) {
        const findingMessage = (finding as Record<string, unknown>).message
        if (typeof findingMessage === 'string' && findingMessage) {
          return findingMessage
        }
      }
    }
  }
  return typeof message === 'string' && message ? message : 'Request failed'
}

function extractCurationApiValidationErrorsFromPayload(payload: unknown): string[] {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return []
  }
  const { detail } = payload as Record<string, unknown>
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) {
    return []
  }
  const detailRecord = detail as Record<string, unknown>
  const validationErrors = extractValidationErrors(detailRecord)
  if (validationErrors.length > 0) {
    return validationErrors
  }
  return extractBlockerMessages(detailRecord)
}

function extractCurationApiErrorCodeFromPayload(payload: unknown): string | null {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return null
  }
  const { detail } = payload as Record<string, unknown>
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) {
    return null
  }
  return refusalCode(detail as Record<string, unknown>)
}

export async function readCurationApiError(response: Response): Promise<string> {
  try {
    return extractCurationApiErrorFromPayload(await response.json() as unknown)
  } catch {
    return 'Request failed'
  }
}

/**
 * A refusal's machine code, for screens with specific handling for that refusal.
 */
export async function readCurationApiErrorCode(response: Response): Promise<string | null> {
  try {
    return extractCurationApiErrorCodeFromPayload(await response.json() as unknown)
  } catch {
    // A body that is not JSON carries no code.
    return null
  }
}

/** Read the error message, optional refusal code, and structured validation errors in one JSON parse. */
export async function readCurationApiErrorDetails(
  response: Response,
): Promise<{ message: string; code: string | null; validationErrors: string[] }> {
  try {
    const payload = await response.json() as unknown
    return {
      message: extractCurationApiErrorFromPayload(payload),
      code: extractCurationApiErrorCodeFromPayload(payload),
      validationErrors: extractCurationApiValidationErrorsFromPayload(payload),
    }
  } catch {
    return { message: 'Request failed', code: null, validationErrors: [] }
  }
}

/** Read both the error message and optional refusal code in a single JSON parse. */
export async function readCurationApiErrorWithCode(
  response: Response,
): Promise<{ message: string; code: string | null }> {
  const { message, code } = await readCurationApiErrorDetails(response)
  return { message, code }
}
