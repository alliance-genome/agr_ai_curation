import type {
  CurationActionLogEntry,
  CurationCandidate,
  CurationBulkAcceptResponse,
  CurationCandidateDraftUpdateResponse,
  CurationEnvelopeFieldPatchResponse,
  CurationDraftField,
  CurationDraftFieldChange,
  CurationReviewSession,
  CurationSubmissionExecuteResponse,
  CurationSubmissionRetryResponse,
  CurationWorkspace,
} from '@/features/curation/types'

function stableSerialize(value: unknown): string {
  if (value === null || value === undefined) {
    return String(value)
  }

  if (typeof value !== 'object') {
    return JSON.stringify(value)
  }

  if (Array.isArray(value)) {
    return `[${value.map(stableSerialize).join(',')}]`
  }

  const entries = Object.entries(value as Record<string, unknown>)
    .sort(([leftKey], [rightKey]) => leftKey.localeCompare(rightKey))
    .map(([key, entryValue]) => `${JSON.stringify(key)}:${stableSerialize(entryValue)}`)

  return `{${entries.join(',')}}`
}

export function areDraftFieldValuesEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) {
    return true
  }

  return stableSerialize(left) === stableSerialize(right)
}

export function resolveEnvelopeFieldPath(field: CurationDraftField): string {
  const sourceFieldPath = field.metadata.source_field_path
  return typeof sourceFieldPath === 'string' && sourceFieldPath.trim().length > 0
    ? sourceFieldPath.trim()
    : field.field_key
}

function addEnvelopeFieldPathCandidate(candidates: Set<string>, rawPath: string): void {
  const path = rawPath.trim()
  if (!path) {
    return
  }
  candidates.add(path)

  const selectorLeafMatch = path.match(/\.(curie|name)$/)
  if (selectorLeafMatch) {
    candidates.add(path.slice(0, -selectorLeafMatch[0].length))
  }
}

export function resolveEnvelopeFieldPathCandidates(field: CurationDraftField): Set<string> {
  const candidates = new Set<string>()

  addEnvelopeFieldPathCandidate(candidates, field.field_key)
  addEnvelopeFieldPathCandidate(candidates, resolveEnvelopeFieldPath(field))

  const materializesTo = field.metadata.materializes_to_field_paths
  if (Array.isArray(materializesTo)) {
    for (const rawPath of materializesTo) {
      if (typeof rawPath === 'string') {
        addEnvelopeFieldPathCandidate(candidates, rawPath)
      }
    }
  }

  return candidates
}

function applyDraftFieldChange(
  field: CurationDraftField,
  change: CurationDraftFieldChange,
): CurationDraftField {
  const nextValue = change.revert_to_seed ? field.seed_value ?? null : change.value ?? null
  const nextDirty = !areDraftFieldValuesEqual(nextValue, field.seed_value ?? null)

  return {
    ...field,
    value: nextValue,
    dirty: nextDirty,
    stale_validation: nextDirty,
  }
}

export function findWorkspaceCandidate(
  workspace: CurationWorkspace,
  candidateId?: string | null,
): CurationCandidate | null {
  if (!candidateId) {
    return null
  }

  return workspace.candidates.find((candidate) => candidate.candidate_id === candidateId) ?? null
}

export function replaceWorkspaceSession(
  workspace: CurationWorkspace,
  session: CurationReviewSession,
): CurationWorkspace {
  return {
    ...workspace,
    session,
  }
}

export function replaceWorkspaceCandidate(
  workspace: CurationWorkspace,
  candidate: CurationCandidate,
): CurationWorkspace {
  return {
    ...workspace,
    candidates: workspace.candidates.map((currentCandidate) =>
      currentCandidate.candidate_id === candidate.candidate_id ? candidate : currentCandidate,
    ),
  }
}

export function replaceWorkspaceCandidateById(
  workspace: CurationWorkspace,
  previousCandidateId: string,
  candidate: CurationCandidate,
): CurationWorkspace {
  return {
    ...workspace,
    candidates: workspace.candidates.map((currentCandidate) =>
      currentCandidate.candidate_id === previousCandidateId ? candidate : currentCandidate,
    ),
  }
}

export function appendWorkspaceCandidate(
  workspace: CurationWorkspace,
  candidate: CurationCandidate,
): CurationWorkspace {
  return {
    ...workspace,
    candidates: [...workspace.candidates, candidate],
  }
}

export function removeWorkspaceCandidate(
  workspace: CurationWorkspace,
  candidateId: string,
): CurationWorkspace {
  return {
    ...workspace,
    candidates: workspace.candidates.filter(
      (candidate) => candidate.candidate_id !== candidateId,
    ),
  }
}

export function appendWorkspaceActionLog(
  workspace: CurationWorkspace,
  actionLogEntry: CurationActionLogEntry,
): CurationWorkspace {
  return {
    ...workspace,
    action_log: [...workspace.action_log, actionLogEntry],
  }
}

export function appendWorkspaceActionLogEntry(
  workspace: CurationWorkspace,
  actionLogEntry: CurationActionLogEntry,
): CurationWorkspace {
  const nextActionLog = workspace.action_log.filter(
    (entry) => entry.action_id !== actionLogEntry.action_id,
  )
  nextActionLog.push(actionLogEntry)

  return {
    ...workspace,
    action_log: nextActionLog,
  }
}

export function updateWorkspaceActiveCandidate(
  workspace: CurationWorkspace,
  candidateId: string | null,
): CurationWorkspace {
  return {
    ...workspace,
    active_candidate_id: candidateId,
    session: {
      ...workspace.session,
      current_candidate_id: candidateId,
    },
  }
}

export function applyDraftFieldChangesToWorkspace(
  workspace: CurationWorkspace,
  candidateId: string,
  fieldChanges: CurationDraftFieldChange[],
): CurationWorkspace {
  const fieldChangesByKey = new Map(
    fieldChanges.map((fieldChange) => [fieldChange.field_key, fieldChange]),
  )

  return {
    ...workspace,
    candidates: workspace.candidates.map((candidate) => {
      if (candidate.candidate_id !== candidateId) {
        return candidate
      }

      return {
        ...candidate,
        draft: {
          ...candidate.draft,
          fields: candidate.draft.fields.map((field) => {
            const change = fieldChangesByKey.get(field.field_key)
            return change ? applyDraftFieldChange(field, change) : field
          }),
        },
      }
    }),
  }
}

export function restoreDraftFieldInWorkspace(
  workspace: CurationWorkspace,
  candidateId: string,
  fieldKey: string,
  restored: {
    value: unknown
    seedValue?: unknown
    dirty: boolean
    staleValidation: boolean
  },
): CurationWorkspace {
  return {
    ...workspace,
    candidates: workspace.candidates.map((candidate) => {
      if (candidate.candidate_id !== candidateId) {
        return candidate
      }

      return {
        ...candidate,
        draft: {
          ...candidate.draft,
          fields: candidate.draft.fields.map((field) => {
            if (field.field_key !== fieldKey) {
              return field
            }
            return {
              ...field,
              value: restored.value,
              ...(restored.seedValue !== undefined ? { seed_value: restored.seedValue } : {}),
              dirty: restored.dirty,
              stale_validation: restored.staleValidation,
            }
          }),
        },
      }
    }),
  }
}

export function mergeSavedDraftIntoWorkspace(
  workspace: CurationWorkspace,
  response: CurationCandidateDraftUpdateResponse,
): CurationWorkspace {
  if (response.action_log_entry && workspace.action_log.some((entry) => entry.action_id === response.action_log_entry?.action_id)) {
    return workspace
  }
  const savedCandidate: CurationCandidate = {
    ...response.candidate,
    draft: response.draft,
    validation: response.validation_snapshot?.summary ?? response.candidate.validation,
  }

  const updated = replaceWorkspaceCandidate(workspace, savedCandidate)
  return response.action_log_entry
    ? appendWorkspaceActionLogEntry(updated, response.action_log_entry)
    : updated
}

export function buildWorkspaceExpectedEnvelopeRevisions(
  candidates: CurationCandidate[],
): Record<string, number> {
  return candidates.reduce<Record<string, number>>((revisions, candidate) => {
    const projectionRef = candidate.projection_ref
    if (!projectionRef) {
      return revisions
    }

    const revision = Number(projectionRef.envelope_revision)
    if (!projectionRef.envelope_id || !Number.isInteger(revision) || revision < 1) {
      return revisions
    }

    const existingRevision = revisions[projectionRef.envelope_id]
    revisions[projectionRef.envelope_id] = existingRevision === undefined
      ? revision
      : Math.min(existingRevision, revision)

    return revisions
  }, {})
}

export function mergeDecisionsIntoWorkspace(
  workspace: CurationWorkspace,
  response: CurationBulkAcceptResponse,
): CurationWorkspace {
  const logged = new Set(workspace.action_log.map((entry) => entry.action_id))
  const newEntries = response.action_log.filter((entry) => !logged.has(entry.action_id))
  // The session and its audit trail are loaded separately. A GET can see
  // the new audit entries after it has already read the old session version.
  if (newEntries.length === 0 && workspace.session.session_version >= response.session.session_version) {
    return workspace
  }

  const candidates = new Map(response.candidates.map((item) => [item.candidate_id, item]))
  const entityTags = new Map(response.entity_tags.map((item) => [item.tag_id, item]))
  const session = response.session.session_version >= workspace.session.session_version
    ? response.session
    : workspace.session
  return {
    ...workspace,
    session,
    active_candidate_id: session.current_candidate_id,
    candidates: workspace.candidates.map((item) => candidates.get(item.candidate_id) ?? item),
    entity_tags: workspace.entity_tags.map((item) => entityTags.get(item.tag_id) ?? item),
    action_log: [...workspace.action_log, ...newEntries],
  }
}

export function mergeSubmissionExecutionIntoWorkspace(
  workspace: CurationWorkspace,
  response: CurationSubmissionExecuteResponse,
): CurationWorkspace {
  const nextSubmissionHistory = [
    response.submission,
    ...workspace.submission_history.filter(
      (submission) => submission.submission_id !== response.submission.submission_id,
    ),
  ]

  return appendWorkspaceActionLogEntry(
    {
      ...workspace,
      session: response.session,
      submission_history: nextSubmissionHistory,
    },
    response.action_log_entry,
  )
}

export function mergeSubmissionRetryIntoWorkspace(
  workspace: CurationWorkspace,
  response: CurationSubmissionRetryResponse,
): CurationWorkspace {
  const nextSubmissionHistory = [
    response.submission,
    ...workspace.submission_history.filter(
      (submission) => submission.submission_id !== response.submission.submission_id,
    ),
  ]
  const marksSubmitted =
    response.submission.status === 'accepted' || response.submission.status === 'queued'
  const nextSession: CurationReviewSession = {
    ...workspace.session,
    latest_submission: response.submission,
    status: marksSubmitted ? 'submitted' : workspace.session.status,
    submitted_at: marksSubmitted
      ? (workspace.session.submitted_at
        ?? response.submission.completed_at
        ?? response.submission.requested_at)
      : workspace.session.submitted_at,
  }

  return appendWorkspaceActionLogEntry(
    {
      ...workspace,
      session: nextSession,
      submission_history: nextSubmissionHistory,
    },
    response.action_log_entry,
  )
}

export function mergeEnvelopeFieldPatchIntoWorkspace(
  workspace: CurationWorkspace,
  response: CurationEnvelopeFieldPatchResponse,
): CurationWorkspace {
  if (response.action_log_entry && workspace.action_log.some((entry) => entry.action_id === response.action_log_entry?.action_id)) {
    return workspace
  }
  let nextWorkspace = workspace

  if (response.session) {
    nextWorkspace = replaceWorkspaceSession(nextWorkspace, response.session)
  }

  const updated = new Map(response.candidates.map((candidate) => [candidate.candidate_id, candidate]))
  nextWorkspace = {
    ...nextWorkspace,
    candidates: nextWorkspace.candidates.map((candidate) => updated.get(candidate.candidate_id) ?? candidate),
  }

  if (response.action_log_entry) {
    nextWorkspace = appendWorkspaceActionLogEntry(nextWorkspace, response.action_log_entry)
  }

  return nextWorkspace
}
