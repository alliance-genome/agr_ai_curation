import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import type {
  CurationCandidate,
  CurationDraftField,
  CurationDraftFieldChange,
  CurationEnvelopeFieldPatchOperation,
  CurationEnvelopeFieldPatchRequest,
  CurationEnvelopeFieldPatchResponse,
  CurationWorkspace,
} from '@/features/curation/types'
import {
  autosaveCurationCandidateDraft,
  patchCurationEnvelopeField,
  updateCurationSession,
} from '@/features/curation/services/curationWorkspaceService'
import { readWorkspace, recordConfirmedWorkspaceUpdate } from './workspaceReads'
import { getEnvInt } from '@/utils/env'
import { useCurationWorkspaceContext } from './CurationWorkspaceContext'
import {
  applyDraftFieldChangesToWorkspace,
  mergeEnvelopeFieldPatchIntoWorkspace,
  mergeSavedDraftIntoWorkspace,
  replaceWorkspaceSession,
  resolveEnvelopeFieldPath,
  updateWorkspaceActiveCandidate,
} from './workspaceState'

const DEFAULT_AUTOSAVE_DEBOUNCE_MS = 2_500
const DEFAULT_DRAFT_AUTOSAVE_MAX_ATTEMPTS = 2
const DEFAULT_DRAFT_AUTOSAVE_RETRY_DELAY_MS = 0

function getDraftAutosaveMaxAttempts(): number {
  return Math.max(
    1,
    getEnvInt(
      'VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS',
      DEFAULT_DRAFT_AUTOSAVE_MAX_ATTEMPTS,
    ),
  )
}

function getDraftAutosaveRetryDelayMs(): number {
  return Math.max(
    0,
    getEnvInt(
      'VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS',
      DEFAULT_DRAFT_AUTOSAVE_RETRY_DELAY_MS,
    ),
  )
}

interface PendingDraftAutosave {
  sessionId: string
  candidateId: string
  draftId: string
  expectedVersion: number | null
  fieldChanges: Map<string, CurationDraftFieldChange>
}

interface PendingEnvelopeFieldPatch {
  candidateId: string
  envelopeId: string
  objectId: string
  fieldKey: string
  fieldPath: string
  expectedRevision: number
  before: unknown
  value: unknown
  confirmUnresolved?: boolean
}

interface PendingEnvelopeAutosave {
  sessionId: string
  candidateId: string
  envelopeId: string
  objectId: string
  expectedRevision: number
  fieldPatches: Map<string, PendingEnvelopeFieldPatch>
}

/** One envelope field edit sent as is (e.g. a curator override or CV selection), outside the draft queue. */
export interface EnvelopeFieldEdit {
  fieldPath: string
  operation: CurationEnvelopeFieldPatchOperation
  before?: unknown
  value?: unknown
  candidateKey?: string | null
  expectedRevision?: number
}

interface FlushOptions {
  keepalive?: boolean
  updateState?: boolean
}

export interface UseAutosaveOptions {
  debounceMs?: number
}

export interface UseAutosaveReturn {
  debounceMs: number
  dirtyFieldKeys: string[]
  isDirty: boolean
  hasPendingEdits: boolean
  isSaving: boolean
  warning: string | null
  queueFieldChange: (fieldChange: CurationDraftFieldChange) => void
  queueFieldChanges: (fieldChanges: CurationDraftFieldChange[]) => void
  flush: () => Promise<boolean>
  // Saves pending edits, then sends one envelope field edit at the envelope's
  // latest known revision, and reloads the workspace. A rejection (its
  // message) or a revision conflict also reloads it and throws, so a retry
  // starts from the stored state.
  submitEnvelopeEdit: (candidateId: string, edit: EnvelopeFieldEdit) => Promise<void>
  clearWarning: () => void
}

function mergePendingFieldChanges(
  pendingDraft: PendingDraftAutosave,
  fieldChanges: CurationDraftFieldChange[],
): PendingDraftAutosave {
  const nextFieldChanges = new Map(pendingDraft.fieldChanges)
  for (const fieldChange of fieldChanges) {
    nextFieldChanges.set(fieldChange.field_key, fieldChange)
  }

  return {
    ...pendingDraft,
    fieldChanges: nextFieldChanges,
  }
}

function upsertPendingDraft(
  pendingDrafts: Map<string, PendingDraftAutosave>,
  pendingDraft: PendingDraftAutosave,
): void {
  pendingDrafts.set(pendingDraft.candidateId, pendingDraft)
}

function hasEnvelopeProjection(candidate: CurationCandidate | null): boolean {
  return Boolean(candidate?.projection_ref)
}

function findCandidateField(
  candidate: CurationCandidate,
  fieldKey: string,
): CurationDraftField | null {
  return candidate.draft.fields.find((field) => field.field_key === fieldKey) ?? null
}

function mergePendingEnvelopePatches(
  pendingEnvelope: PendingEnvelopeAutosave,
  fieldPatches: PendingEnvelopeFieldPatch[],
): PendingEnvelopeAutosave {
  const nextFieldPatches = new Map(pendingEnvelope.fieldPatches)

  for (const fieldPatch of fieldPatches) {
    const existingPatch = nextFieldPatches.get(fieldPatch.fieldPath)
    nextFieldPatches.set(
      fieldPatch.fieldPath,
      existingPatch
        ? {
            ...fieldPatch,
            expectedRevision: existingPatch.expectedRevision,
            before: existingPatch.before,
          }
        : fieldPatch,
    )
  }

  return {
    ...pendingEnvelope,
    fieldPatches: nextFieldPatches,
  }
}

function upsertPendingEnvelope(
  pendingEnvelopes: Map<string, PendingEnvelopeAutosave>,
  pendingEnvelope: PendingEnvelopeAutosave,
): void {
  pendingEnvelopes.set(pendingEnvelope.candidateId, pendingEnvelope)
}

// The backend rejected an edit (e.g. a resolvable value edited as plain data,
// 400, a saved profile's conformance rule, 422, or a session or envelope that
// is not the curator's or no longer exists, 404): retrying the same edit can
// never succeed.
function isRejectedEdit(error: unknown): error is Error & { status: number } {
  return (
    error instanceof Error
    && 'status' in error
    && (error.status === 400 || error.status === 404 || error.status === 422)
  )
}

// A 404 means the session or envelope is gone or is not the curator's; the
// server's wording names internal identifiers, so the curator sees this line.
const UNAVAILABLE_RECORD_WARNING =
  'This change was not saved. The record or session is no longer available; refresh the page to see the current state.'

function isVersionConflict(error: unknown): boolean {
  return Boolean(
    error
    && typeof error === 'object'
    && 'status' in error
    && error.status === 409,
  )
}

function updatePendingEnvelopeRevision(
  pendingEnvelope: PendingEnvelopeAutosave,
  expectedRevision: number,
): PendingEnvelopeAutosave {
  return {
    ...pendingEnvelope,
    expectedRevision,
    fieldPatches: new Map(
      Array.from(pendingEnvelope.fieldPatches.entries()).map(([fieldPath, fieldPatch]) => [
        fieldPath,
        {
          ...fieldPatch,
          expectedRevision,
        },
      ]),
    ),
  }
}

function envelopePatchesToDraftFieldChanges(
  fieldPatches: PendingEnvelopeFieldPatch[],
): CurationDraftFieldChange[] {
  return fieldPatches.map((fieldPatch) => ({
    field_key: fieldPatch.fieldKey,
    value: fieldPatch.value,
    confirm_unresolved: fieldPatch.confirmUnresolved,
  }))
}

function collectPendingEnvelopeDraftFieldChanges(
  inFlightFieldPatches: PendingEnvelopeFieldPatch[],
  pendingEnvelope?: PendingEnvelopeAutosave,
): CurationDraftFieldChange[] {
  const pendingFieldPatches = pendingEnvelope
    ? Array.from(pendingEnvelope.fieldPatches.values())
    : []

  return envelopePatchesToDraftFieldChanges([
    ...inFlightFieldPatches,
    ...pendingFieldPatches,
  ])
}

function buildEnvelopeFieldPatch(args: {
  candidate: CurationCandidate
  fieldChange: CurationDraftFieldChange
  expectedRevision: number
}): PendingEnvelopeFieldPatch | null {
  const projectionRef = args.candidate.projection_ref
  if (!projectionRef) {
    return null
  }

  const field = findCandidateField(args.candidate, args.fieldChange.field_key)
  if (!field) {
    return null
  }

  const fieldPath = resolveEnvelopeFieldPath(field)
  const value = args.fieldChange.revert_to_seed
    ? field.seed_value ?? null
    : args.fieldChange.value ?? null

  return {
    candidateId: args.candidate.candidate_id,
    envelopeId: projectionRef.envelope_id,
    objectId: projectionRef.object_id,
    fieldKey: field.field_key,
    fieldPath,
    expectedRevision: args.expectedRevision,
    before: field.value ?? null,
    value,
    confirmUnresolved: args.fieldChange.confirm_unresolved,
  }
}

export function useAutosave(
  options: UseAutosaveOptions = {},
): UseAutosaveReturn {
  const debounceMs = options.debounceMs ?? DEFAULT_AUTOSAVE_DEBOUNCE_MS
  const { activeCandidate, activeCandidateId, session, setWorkspace, workspace } =
    useCurationWorkspaceContext()
  const [isSaving, setIsSaving] = useState(false)
  const [hasQueuedEdits, setHasQueuedEdits] = useState(false)
  const [warning, setWarning] = useState<string | null>(null)
  const timerRef = useRef<number | null>(null)
  const scheduledCandidateIdRef = useRef<string | null>(null)
  const pendingDraftsRef = useRef<Map<string, PendingDraftAutosave>>(new Map())
  const inFlightDraftsRef = useRef<Map<string, PendingDraftAutosave>>(new Map())
  const pendingEnvelopesRef = useRef<Map<string, PendingEnvelopeAutosave>>(new Map())
  const inFlightEnvelopesRef = useRef<Map<string, PendingEnvelopeAutosave>>(new Map())
  const draftVersionsRef = useRef<Map<string, number | null>>(new Map())
  const envelopeRevisionsRef = useRef<Map<string, number>>(new Map())
  const draftConflictsRef = useRef<Set<string>>(new Set())
  const envelopeConflictsRef = useRef<Set<string>>(new Set())
  const previousActiveCandidateIdRef = useRef<string | null>(activeCandidateId)
  const mountedRef = useRef(true)
  const saveSequenceRef = useRef<Promise<boolean> | null>(null)
  const trackSave = useCallback((result: Promise<boolean>) => {
    const pending = result.catch(() => false)
    saveSequenceRef.current = pending
    void pending.then(() => {
      if (saveSequenceRef.current !== pending) return
      saveSequenceRef.current = null
      if (mountedRef.current) {
        setHasQueuedEdits(
          pendingDraftsRef.current.size > 0
          || Array.from(pendingEnvelopesRef.current.values()).some(item => item.fieldPatches.size > 0),
        )
      }
    })
  }, [])
  const inProgressRequestRef = useRef<Promise<boolean> | null>(null)
  const pauseInFlightRef = useRef(false)
  const sessionStatusRef = useRef(session.status)
  const flushAllPendingChangesRef = useRef<
    ((options?: FlushOptions) => Promise<boolean>) | null
  >(null)
  const pauseSessionRef = useRef<((options?: FlushOptions) => Promise<boolean>) | null>(null)

  useEffect(() => {
    const previousDraftVersions = draftVersionsRef.current
    const previousEnvelopeRevisions = envelopeRevisionsRef.current
    const nextDraftVersions = new Map(
      workspace.candidates.map((candidate) => [candidate.candidate_id, candidate.draft.version]),
    )
    // Several candidates can project one envelope and carry different
    // revisions; an envelope's revision only grows, so keep the newest known.
    const nextEnvelopeRevisions = new Map<string, number>()
    for (const candidate of workspace.candidates) {
      const projectionRef = candidate.projection_ref
      if (!projectionRef) {
        continue
      }
      nextEnvelopeRevisions.set(
        projectionRef.envelope_id,
        Math.max(
          projectionRef.envelope_revision,
          nextEnvelopeRevisions.get(projectionRef.envelope_id) ?? 0,
          previousEnvelopeRevisions.get(projectionRef.envelope_id) ?? 0,
        ),
      )
    }
    draftVersionsRef.current = nextDraftVersions
    envelopeRevisionsRef.current = nextEnvelopeRevisions

    let rebasedWorkspace = workspace
    let restoredLocalChanges = false

    for (const candidate of workspace.candidates) {
      const candidateId = candidate.candidate_id
      const pendingDraft = pendingDraftsRef.current.get(candidateId)
      if (
        pendingDraft
        && draftConflictsRef.current.has(candidateId)
        && previousDraftVersions.get(candidateId) !== candidate.draft.version
      ) {
        const rebasedDraft = {
          ...pendingDraft,
          draftId: candidate.draft.draft_id,
          expectedVersion: candidate.draft.version,
        }
        pendingDraftsRef.current.set(candidateId, rebasedDraft)
        draftConflictsRef.current.delete(candidateId)
        rebasedWorkspace = applyDraftFieldChangesToWorkspace(
          rebasedWorkspace,
          candidateId,
          Array.from(rebasedDraft.fieldChanges.values()),
        )
        restoredLocalChanges = true
      }

      const projectionRef = candidate.projection_ref
      const pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
      if (
        !projectionRef
        || !pendingEnvelope
        || !envelopeConflictsRef.current.has(candidateId)
      ) {
        continue
      }
      const previousRevision =
        previousEnvelopeRevisions.get(pendingEnvelope.envelopeId)
        ?? pendingEnvelope.expectedRevision
      const authoritativeProjectionChanged =
        projectionRef.envelope_id !== pendingEnvelope.envelopeId
        || projectionRef.object_id !== pendingEnvelope.objectId
        || projectionRef.envelope_revision !== previousRevision
      if (!authoritativeProjectionChanged) {
        continue
      }

      const rebasedPatches = new Map<string, PendingEnvelopeFieldPatch>()
      let canRebase = true
      for (const localPatch of pendingEnvelope.fieldPatches.values()) {
        const authoritativeField = findCandidateField(candidate, localPatch.fieldKey)
        if (!authoritativeField) {
          canRebase = false
          break
        }
        const fieldPath = resolveEnvelopeFieldPath(authoritativeField)
        rebasedPatches.set(fieldPath, {
          ...localPatch,
          envelopeId: projectionRef.envelope_id,
          objectId: projectionRef.object_id,
          fieldPath,
          expectedRevision: projectionRef.envelope_revision,
          before: authoritativeField.value ?? null,
        })
      }
      if (!canRebase) {
        continue
      }

      const rebasedEnvelope = {
        ...pendingEnvelope,
        envelopeId: projectionRef.envelope_id,
        objectId: projectionRef.object_id,
        expectedRevision: projectionRef.envelope_revision,
        fieldPatches: rebasedPatches,
      }
      pendingEnvelopesRef.current.set(candidateId, rebasedEnvelope)
      envelopeConflictsRef.current.delete(candidateId)
      rebasedWorkspace = applyDraftFieldChangesToWorkspace(
        rebasedWorkspace,
        candidateId,
        envelopePatchesToDraftFieldChanges(Array.from(rebasedPatches.values())),
      )
      restoredLocalChanges = true
    }

    if (restoredLocalChanges) {
      setWorkspace(rebasedWorkspace)
    }
  }, [setWorkspace, workspace])

  useEffect(() => {
    sessionStatusRef.current = session.status
  }, [session.status])

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current)
      timerRef.current = null
      scheduledCandidateIdRef.current = null
    }
  }, [])

  const dirtyFieldKeys = useMemo(
    () =>
      activeCandidate?.draft.fields
        .filter((field) => field.dirty)
        .map((field) => field.field_key) ?? [],
    [activeCandidate],
  )

  const refreshAndRebaseDraft = useCallback(
    async (
      candidateId: string,
      conflictedDraft: PendingDraftAutosave,
      options?: FlushOptions,
    ): Promise<boolean> => {
      const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
      const localDraft = nextPendingDraft
        ? mergePendingFieldChanges(
            {
              ...conflictedDraft,
              draftId: nextPendingDraft.draftId,
            },
            Array.from(nextPendingDraft.fieldChanges.values()),
          )
        : conflictedDraft

      pendingDraftsRef.current.set(candidateId, localDraft)
      draftConflictsRef.current.add(candidateId)

      try {
        const authoritativeWorkspace = await readWorkspace(localDraft.sessionId)
        const authoritativeCandidate = authoritativeWorkspace.candidates.find(
          (candidate) => candidate.candidate_id === candidateId,
        )
        if (!authoritativeCandidate) {
          throw new Error('The conflicted draft candidate is no longer available.')
        }

        // Rebase policy: the server owns untouched fields, while the newest queued
        // local change wins for each field the curator explicitly edited.
        const queuedDuringRefresh = pendingDraftsRef.current.get(candidateId)
        const latestLocalDraft = queuedDuringRefresh
          ? mergePendingFieldChanges(
              localDraft,
              Array.from(queuedDuringRefresh.fieldChanges.values()),
            )
          : localDraft
        const rebasedDraft: PendingDraftAutosave = {
          ...latestLocalDraft,
          draftId: authoritativeCandidate.draft.draft_id,
          expectedVersion: authoritativeCandidate.draft.version,
        }
        pendingDraftsRef.current.set(candidateId, rebasedDraft)
        draftVersionsRef.current.set(candidateId, authoritativeCandidate.draft.version)
        draftConflictsRef.current.delete(candidateId)

        if (options?.updateState !== false && mountedRef.current) {
          setWorkspace(
            applyDraftFieldChangesToWorkspace(
              authoritativeWorkspace,
              candidateId,
              Array.from(rebasedDraft.fieldChanges.values()),
            ),
          )
          setWarning(
            'This draft changed on the server. Your local edits were rebased onto the latest version; save again to confirm them.',
          )
        }
        return true
      } catch {
        if (options?.updateState !== false && mountedRef.current) {
          setWarning(
            'This draft changed on the server, but the latest version could not be loaded. Your local edits remain available; retry to refresh before saving.',
          )
        }
        return false
      }
    },
    [setWorkspace],
  )

  const refreshAndRebaseEnvelope = useCallback(
    async (
      candidateId: string,
      conflictedEnvelope: PendingEnvelopeAutosave,
      options?: FlushOptions,
    ): Promise<boolean> => {
      const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
      const localEnvelope = nextPendingEnvelope
        ? mergePendingEnvelopePatches(
            conflictedEnvelope,
            Array.from(nextPendingEnvelope.fieldPatches.values()),
          )
        : conflictedEnvelope

      pendingEnvelopesRef.current.set(candidateId, localEnvelope)
      envelopeConflictsRef.current.add(candidateId)

      try {
        const authoritativeWorkspace = await readWorkspace(localEnvelope.sessionId)
        const authoritativeCandidate = authoritativeWorkspace.candidates.find(
          (candidate) => candidate.candidate_id === candidateId,
        )
        const projectionRef = authoritativeCandidate?.projection_ref
        if (!authoritativeCandidate || !projectionRef) {
          throw new Error('The conflicted envelope candidate is no longer available.')
        }

        // Envelope rebases use the same field-level policy and also refresh each
        // patch's `before` value so the next request carries a fresh precondition.
        const queuedDuringRefresh = pendingEnvelopesRef.current.get(candidateId)
        const latestLocalEnvelope = queuedDuringRefresh
          ? mergePendingEnvelopePatches(
              localEnvelope,
              Array.from(queuedDuringRefresh.fieldPatches.values()),
            )
          : localEnvelope
        const rebasedPatches = new Map<string, PendingEnvelopeFieldPatch>()
        for (const localPatch of latestLocalEnvelope.fieldPatches.values()) {
          const authoritativeField = findCandidateField(
            authoritativeCandidate,
            localPatch.fieldKey,
          )
          if (!authoritativeField) {
            throw new Error(`The conflicted field ${localPatch.fieldKey} is no longer available.`)
          }
          const fieldPath = resolveEnvelopeFieldPath(authoritativeField)
          rebasedPatches.set(fieldPath, {
            ...localPatch,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            fieldPath,
            expectedRevision: projectionRef.envelope_revision,
            before: authoritativeField.value ?? null,
          })
        }

        const rebasedEnvelope: PendingEnvelopeAutosave = {
          ...latestLocalEnvelope,
          envelopeId: projectionRef.envelope_id,
          objectId: projectionRef.object_id,
          expectedRevision: projectionRef.envelope_revision,
          fieldPatches: rebasedPatches,
        }
        pendingEnvelopesRef.current.set(candidateId, rebasedEnvelope)
        envelopeRevisionsRef.current.set(
          projectionRef.envelope_id,
          projectionRef.envelope_revision,
        )
        envelopeConflictsRef.current.delete(candidateId)

        if (options?.updateState !== false && mountedRef.current) {
          setWorkspace(
            applyDraftFieldChangesToWorkspace(
              authoritativeWorkspace,
              candidateId,
              envelopePatchesToDraftFieldChanges(Array.from(rebasedPatches.values())),
            ),
          )
          setWarning(
            'This envelope changed on the server. Your local edits were rebased onto the latest revision; save again to confirm them.',
          )
        }
        return true
      } catch {
        if (options?.updateState !== false && mountedRef.current) {
          setWarning(
            'This envelope changed on the server, but the latest revision could not be loaded. Your local edits remain available; retry to refresh before saving.',
          )
        }
        return false
      }
    },
    [setWorkspace],
  )

  const flushPendingCandidate = useCallback(
    async (
      candidateId: string,
      options?: FlushOptions,
    ): Promise<boolean> => {
      let pendingDraft = pendingDraftsRef.current.get(candidateId)
      if (!pendingDraft || pendingDraft.fieldChanges.size === 0) {
        return true
      }

      if (draftConflictsRef.current.has(candidateId)) {
        const refreshed = await refreshAndRebaseDraft(candidateId, pendingDraft, options)
        if (!refreshed) {
          return false
        }
        pendingDraft = pendingDraftsRef.current.get(candidateId)
        if (!pendingDraft) {
          return true
        }
      }

      pendingDraftsRef.current.delete(candidateId)
      inFlightDraftsRef.current.set(candidateId, pendingDraft)
      if (scheduledCandidateIdRef.current === candidateId) {
        clearTimer()
      }

      if (options?.updateState !== false && mountedRef.current) {
        setIsSaving(true)
      }

      const request = {
        session_id: pendingDraft.sessionId,
        candidate_id: pendingDraft.candidateId,
        draft_id: pendingDraft.draftId,
        expected_version: pendingDraft.expectedVersion,
        field_changes: Array.from(pendingDraft.fieldChanges.values()),
        autosave: true,
      }

      try {
        let response: Awaited<ReturnType<typeof autosaveCurationCandidateDraft>> | undefined
        const maxAttempts = getDraftAutosaveMaxAttempts()

        for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
          try {
            response = await autosaveCurationCandidateDraft(request, {
              keepalive: options?.keepalive,
            })
            break
          } catch (error) {
            if (isVersionConflict(error) || attempt === maxAttempts) {
              throw error
            }
            const retryDelayMs = getDraftAutosaveRetryDelayMs()
            if (retryDelayMs > 0) {
              await new Promise<void>((resolve) => window.setTimeout(resolve, retryDelayMs))
            }
          }
        }

        if (!response) {
          throw new Error('Draft autosave completed without a response.')
        }

        const saved = response
        if (saved.action_log_entry) {
          recordConfirmedWorkspaceUpdate(pendingDraft.sessionId, (current) => mergeSavedDraftIntoWorkspace(current, saved))
        }
        const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
        if (options?.updateState !== false && mountedRef.current) {
          setWorkspace((currentWorkspace) => {
            const mergedWorkspace = mergeSavedDraftIntoWorkspace(currentWorkspace, response)
            if (!nextPendingDraft) {
              return mergedWorkspace
            }

            return applyDraftFieldChangesToWorkspace(
              mergedWorkspace,
              candidateId,
              Array.from(nextPendingDraft.fieldChanges.values()),
            )
          })
          setWarning(null)
        }

        draftVersionsRef.current.set(candidateId, response.draft.version)
        if (nextPendingDraft) {
          upsertPendingDraft(pendingDraftsRef.current, {
            ...nextPendingDraft,
            draftId: response.draft.draft_id,
            expectedVersion: response.draft.version,
          })
        }

        return true
      } catch (error) {
        if (isVersionConflict(error)) {
          await refreshAndRebaseDraft(candidateId, pendingDraft, options)
          return false
        }

        const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
        if (nextPendingDraft) {
          upsertPendingDraft(
            pendingDraftsRef.current,
            mergePendingFieldChanges(
              {
                ...pendingDraft,
                draftId: nextPendingDraft.draftId,
              },
              Array.from(nextPendingDraft.fieldChanges.values()),
            ),
          )
        } else {
          upsertPendingDraft(pendingDraftsRef.current, pendingDraft)
        }

        if (options?.updateState !== false && mountedRef.current) {
          setWarning(
            'Autosave could not reach the server. Your draft changes remain local and can be retried.',
          )
        }

        return false
      } finally {
        inFlightDraftsRef.current.delete(candidateId)
        if (options?.updateState !== false && mountedRef.current) {
          setIsSaving(false)
        }
      }
    },
    [clearTimer, refreshAndRebaseDraft, setWorkspace],
  )

  const applySavedEnvelopePatch = useCallback((
    response: CurationEnvelopeFieldPatchResponse,
    remaining: PendingEnvelopeFieldPatch[] = [],
  ) => {
    if (response.session && response.action_log_entry) {
      recordConfirmedWorkspaceUpdate(response.session.session_id, (current) => mergeEnvelopeFieldPatchIntoWorkspace(current, response))
    }
    setWorkspace((current) => {
      let updated = mergeEnvelopeFieldPatchIntoWorkspace(current, response)
      for (const { candidate_id } of response.candidates) {
        const edits = collectPendingEnvelopeDraftFieldChanges(
          remaining.filter((patch) => patch.candidateId === candidate_id),
          pendingEnvelopesRef.current.get(candidate_id),
        )
        if (edits.length) updated = applyDraftFieldChangesToWorkspace(updated, candidate_id, edits)
      }
      return updated
    })
  }, [setWorkspace])

  const flushPendingEnvelopeCandidate = useCallback(
    async (
      candidateId: string,
      options?: FlushOptions,
    ): Promise<boolean> => {
      let pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
      if (!pendingEnvelope || pendingEnvelope.fieldPatches.size === 0) {
        return true
      }
      if (envelopeConflictsRef.current.has(candidateId)) {
        const refreshed = await refreshAndRebaseEnvelope(candidateId, pendingEnvelope, options)
        if (!refreshed) {
          return false
        }
        pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        if (!pendingEnvelope) {
          return true
        }
      }

      pendingEnvelopesRef.current.delete(candidateId)
      inFlightEnvelopesRef.current.set(candidateId, pendingEnvelope)
      if (scheduledCandidateIdRef.current === candidateId) {
        clearTimer()
      }

      if (options?.updateState !== false && mountedRef.current) {
        setIsSaving(true)
      }

      const fieldPatches = Array.from(pendingEnvelope.fieldPatches.values())
      let remainingFieldPatches = fieldPatches
      let latestRevision =
        envelopeRevisionsRef.current.get(pendingEnvelope.envelopeId)
        ?? pendingEnvelope.expectedRevision

      try {
        for (let index = 0; index < fieldPatches.length; index += 1) {
          const fieldPatch = fieldPatches[index]
          if (!fieldPatch) {
            continue
          }
          remainingFieldPatches = fieldPatches.slice(index)

          const request: CurationEnvelopeFieldPatchRequest = {
            session_id: pendingEnvelope.sessionId,
            envelope_id: fieldPatch.envelopeId,
            expected_revision: latestRevision,
            object_id: fieldPatch.objectId,
            field_path: fieldPatch.fieldPath,
            operation: 'replace',
            before: fieldPatch.before ?? null,
            value: fieldPatch.value ?? null,
            ...(fieldPatch.confirmUnresolved ? { confirm_unresolved: true } : {}),
          }

          const response = await patchCurationEnvelopeField(request, {
            keepalive: options?.keepalive,
          })
          latestRevision = response.envelope_revision
          remainingFieldPatches = fieldPatches.slice(index + 1)
          envelopeRevisionsRef.current.set(response.envelope_id, response.envelope_revision)

          if (options?.updateState !== false && mountedRef.current) {
            applySavedEnvelopePatch(response, remainingFieldPatches)
          }
        }

        const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        if (nextPendingEnvelope) {
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            updatePendingEnvelopeRevision(nextPendingEnvelope, latestRevision),
          )
        }

        if (options?.updateState !== false && mountedRef.current) {
          setWarning(null)
        }

        return true
      } catch (error) {
        const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        const envelopeToRequeue = updatePendingEnvelopeRevision(
          {
            ...pendingEnvelope,
            fieldPatches: new Map(
              remainingFieldPatches.map((fieldPatch) => [fieldPatch.fieldPath, fieldPatch]),
            ),
          },
          latestRevision,
        )

        if (isVersionConflict(error)) {
          await refreshAndRebaseEnvelope(candidateId, envelopeToRequeue, options)
          return false
        }

        if (isRejectedEdit(error)) {
          // Drop the rejected edit instead of retrying it; the workspace is
          // refreshed so the field shows its stored value again.
          await refreshAndRebaseEnvelope(
            candidateId,
            {
              ...envelopeToRequeue,
              fieldPatches: new Map(
                remainingFieldPatches.slice(1).map((fieldPatch) => [fieldPatch.fieldPath, fieldPatch]),
              ),
            },
            options,
          )
          if (options?.updateState !== false && mountedRef.current) {
            setWarning(
              error.status === 404
                ? UNAVAILABLE_RECORD_WARNING
                : `This change was not saved: ${error.message}`,
            )
          }
          return false
        }

        if (nextPendingEnvelope) {
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            mergePendingEnvelopePatches(
              envelopeToRequeue,
              Array.from(nextPendingEnvelope.fieldPatches.values()),
            ),
          )
        } else {
          upsertPendingEnvelope(pendingEnvelopesRef.current, envelopeToRequeue)
        }

        if (options?.updateState !== false && mountedRef.current) {
          setWarning(
            'Autosave could not patch the envelope field. Your edits remain local and can be retried.',
          )
        }

        return false
      } finally {
        inFlightEnvelopesRef.current.delete(candidateId)
        if (options?.updateState !== false && mountedRef.current) {
          setIsSaving(false)
        }
      }
    },
    [applySavedEnvelopePatch, clearTimer, refreshAndRebaseEnvelope],
  )

  const flushPendingChanges = useCallback(
    async (
      candidateId?: string,
      options?: FlushOptions,
    ): Promise<boolean> => {
      const targetCandidateId =
        candidateId ?? scheduledCandidateIdRef.current ?? activeCandidateId

      if (!targetCandidateId) {
        return true
      }

      const nextSave = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        const draftSaved = await flushPendingCandidate(targetCandidateId, options)
        const envelopeSaved = await flushPendingEnvelopeCandidate(targetCandidateId, options)
        return draftSaved && envelopeSaved
      })
      trackSave(nextSave)
      return nextSave
    },
    [activeCandidateId, flushPendingCandidate, flushPendingEnvelopeCandidate, trackSave],
  )

  const flushAllPendingChanges = useCallback(
    async (options?: FlushOptions): Promise<boolean> => {
      clearTimer()

      // An in-flight save has already removed its fields from the pending maps.
      while (saveSequenceRef.current) {
        if (!await saveSequenceRef.current) return false
      }
      const pendingCandidateIds = new Set([
        ...pendingDraftsRef.current.keys(),
        ...pendingEnvelopesRef.current.keys(),
      ])
      let allSucceeded = true
      for (const candidateId of pendingCandidateIds) {
        const candidateSaved = await flushPendingChanges(candidateId, options)
        allSucceeded = candidateSaved && allSucceeded
      }

      return allSucceeded
    },
    [clearTimer, flushPendingChanges],
  )

  const ensureSessionInProgress = useCallback(async (): Promise<boolean> => {
    if (session.status !== 'new') {
      return true
    }

    if (inProgressRequestRef.current) {
      return inProgressRequestRef.current
    }

    inProgressRequestRef.current = updateCurationSession({
      session_id: session.session_id,
      status: 'in_progress',
    })
      .then((response) => {
        sessionStatusRef.current = response.session.status
        if (mountedRef.current) {
          setWorkspace((currentWorkspace) =>
            updateWorkspaceActiveCandidate(
              replaceWorkspaceSession(currentWorkspace, {
                ...response.session,
                session_version: Math.max(
                  currentWorkspace.session.session_version,
                  response.session.session_version,
                ),
              }),
              currentWorkspace.active_candidate_id ??
                currentWorkspace.session.current_candidate_id ??
                null,
            ),
          )
        }

        return true
      })
      .catch(() => {
        if (mountedRef.current) {
          setWarning('Unable to mark this session as in progress yet.')
        }

        return false
      })
      .finally(() => {
        inProgressRequestRef.current = null
      })

    return inProgressRequestRef.current
  }, [session.session_id, session.status, setWorkspace])

  const pauseSession = useCallback(
    async (options?: FlushOptions): Promise<boolean> => {
      if (pauseInFlightRef.current) {
        return true
      }

      pauseInFlightRef.current = true

      try {
        if (sessionStatusRef.current !== 'in_progress' && inProgressRequestRef.current) {
          const advancedToInProgress = await inProgressRequestRef.current
          if (!advancedToInProgress) {
            return true
          }
        }

        if (sessionStatusRef.current !== 'in_progress') {
          return true
        }

        const response = await updateCurationSession(
          {
            session_id: workspace.session.session_id,
            status: 'paused',
          },
          { keepalive: options?.keepalive },
        )

        if (options?.updateState !== false && mountedRef.current) {
          setWorkspace((currentWorkspace) =>
            updateWorkspaceActiveCandidate(
              replaceWorkspaceSession(currentWorkspace, {
                ...response.session,
                session_version: Math.max(
                  currentWorkspace.session.session_version,
                  response.session.session_version,
                ),
              }),
              currentWorkspace.active_candidate_id ??
                currentWorkspace.session.current_candidate_id ??
                null,
            ),
          )
        }

        sessionStatusRef.current = response.session.status

        return true
      } catch {
        if (options?.updateState !== false && mountedRef.current) {
          setWarning('Unable to pause this session before leaving.')
        }

        return false
      } finally {
        pauseInFlightRef.current = false
      }
    },
    [setWorkspace, workspace.session.session_id],
  )

  const scheduleAutosave = useCallback(
    (candidateId: string) => {
      // Edits queued during conflict recovery need confirmation after the rebase.
      if (draftConflictsRef.current.has(candidateId) || envelopeConflictsRef.current.has(candidateId)) {
        return
      }
      clearTimer()
      scheduledCandidateIdRef.current = candidateId
      timerRef.current = window.setTimeout(() => {
        void flushPendingChanges(candidateId)
      }, debounceMs)
    },
    [clearTimer, debounceMs, flushPendingChanges],
  )

  const queueFieldChanges = useCallback(
    (fieldChanges: CurationDraftFieldChange[]) => {
      if (!activeCandidate || fieldChanges.length === 0) {
        return
      }

      void ensureSessionInProgress()
      setWarning(null)
      setWorkspace((currentWorkspace) =>
        applyDraftFieldChangesToWorkspace(
          currentWorkspace,
          activeCandidate.candidate_id,
          fieldChanges,
        ),
      )

      const candidateId = activeCandidate.candidate_id
      const projectionRef = activeCandidate.projection_ref

      if (hasEnvelopeProjection(activeCandidate) && projectionRef) {
        const existingPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        const inFlightEnvelope = inFlightEnvelopesRef.current.get(candidateId)
        const knownEnvelopeRevision =
          envelopeRevisionsRef.current.get(projectionRef.envelope_id)
          ?? projectionRef.envelope_revision
        const expectedRevision =
          existingPendingEnvelope?.expectedRevision
          ?? inFlightEnvelope?.expectedRevision
          ?? knownEnvelopeRevision
        const fieldPatches = fieldChanges
          .map((fieldChange) =>
            buildEnvelopeFieldPatch({
              candidate: activeCandidate,
              fieldChange,
              expectedRevision,
            }))
          .filter((fieldPatch): fieldPatch is PendingEnvelopeFieldPatch =>
            fieldPatch !== null)

        if (fieldPatches.length > 0) {
          const nextPendingEnvelope = existingPendingEnvelope ?? {
            sessionId: session.session_id,
            candidateId,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            expectedRevision,
            fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
          }

          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            mergePendingEnvelopePatches(nextPendingEnvelope, fieldPatches),
          )
          setHasQueuedEdits(true)
        }

        scheduleAutosave(candidateId)
        return
      }

      const existingPendingDraft = pendingDraftsRef.current.get(candidateId)
      const inFlightDraft = inFlightDraftsRef.current.get(candidateId)
      const knownDraftVersion =
        draftVersionsRef.current.get(candidateId) ?? activeCandidate.draft.version

      const nextPendingDraft = existingPendingDraft ?? {
        sessionId: session.session_id,
        candidateId,
        draftId: activeCandidate.draft.draft_id,
        expectedVersion: inFlightDraft?.expectedVersion ?? knownDraftVersion,
        fieldChanges: new Map<string, CurationDraftFieldChange>(),
      }

      upsertPendingDraft(
        pendingDraftsRef.current,
        mergePendingFieldChanges(nextPendingDraft, fieldChanges),
      )
      setHasQueuedEdits(true)

      scheduleAutosave(candidateId)
    },
    [
      activeCandidate,
      ensureSessionInProgress,
      scheduleAutosave,
      session.session_id,
      setWorkspace,
    ],
  )

  const queueFieldChange = useCallback(
    (fieldChange: CurationDraftFieldChange) => {
      queueFieldChanges([fieldChange])
    },
    [queueFieldChanges],
  )

  const flush = useCallback(async () => {
    return flushAllPendingChanges()
  }, [flushAllPendingChanges])

  const refreshWorkspace = useCallback(async (sessionId: string): Promise<CurationWorkspace> => {
    const authoritativeWorkspace = await readWorkspace(sessionId)
    let refreshedWorkspace = authoritativeWorkspace
    for (const pendingEnvelope of pendingEnvelopesRef.current.values()) {
      refreshedWorkspace = applyDraftFieldChangesToWorkspace(
        refreshedWorkspace,
        pendingEnvelope.candidateId,
        envelopePatchesToDraftFieldChanges(Array.from(pendingEnvelope.fieldPatches.values())),
      )
    }
    for (const pendingDraft of pendingDraftsRef.current.values()) {
      refreshedWorkspace = applyDraftFieldChangesToWorkspace(
        refreshedWorkspace,
        pendingDraft.candidateId,
        Array.from(pendingDraft.fieldChanges.values()),
      )
    }
    if (mountedRef.current) {
      setWorkspace(refreshedWorkspace)
    }
    return refreshedWorkspace
  }, [setWorkspace])

  const submitEnvelopeEdit = useCallback(
    async (candidateId: string, edit: EnvelopeFieldEdit): Promise<void> => {
      if (!(await flushAllPendingChanges())) {
        throw new Error('Save or discard the pending edits of this record first, then try again.')
      }
      const candidate = workspace.candidates.find((item) => item.candidate_id === candidateId)
      const projectionRef = candidate?.projection_ref
      if (!projectionRef) {
        throw new Error(`Candidate '${candidateId}' has no envelope projection to edit`)
      }

      const submission = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (mountedRef.current) {
          setIsSaving(true)
        }
        try {
          const isPickerSelection = typeof edit.candidateKey === 'string' && edit.candidateKey.length > 0
          const response = await patchCurationEnvelopeField({
            session_id: session.session_id,
            envelope_id: projectionRef.envelope_id,
            expected_revision:
              edit.expectedRevision
              ?? envelopeRevisionsRef.current.get(projectionRef.envelope_id)
              ?? projectionRef.envelope_revision,
            object_id: projectionRef.object_id,
            field_path: edit.fieldPath,
            operation: edit.operation,
            ...(isPickerSelection
              ? { candidate_key: edit.candidateKey }
              : { before: edit.before ?? null, value: edit.value ?? null }),
          })
          envelopeRevisionsRef.current.set(response.envelope_id, response.envelope_revision)
          if (mountedRef.current) {
            applySavedEnvelopePatch(response)
            setWarning(null)
          }
          // An accepted edit also resolves findings on the value and can reach
          // other objects (a value followed from a linked object): reload the
          // workspace so every row and its warnings read the new revision. The
          // edit is saved either way, so a failed reload is only a warning.
          try {
            await refreshWorkspace(session.session_id)
          } catch {
            if (mountedRef.current) {
              setWarning(
                'Your change was saved, but the latest review could not be loaded. Reload the page to see it.',
              )
            }
          }
        } catch (error) {
          if (isRejectedEdit(error) || isVersionConflict(error)) {
            // A rejected edit also moves the envelope to a new revision. The
            // rejection is what the curator needs to see, even if this fails.
            try {
              await refreshWorkspace(session.session_id)
            } catch {
              // The rejection below is reported; a later save reloads again.
            }
          }
          throw error
        } finally {
          if (mountedRef.current) {
            setIsSaving(false)
          }
        }
      })
      trackSave(submission.then(() => true))
      return submission
    },
    [applySavedEnvelopePatch, flushAllPendingChanges, refreshWorkspace, session.session_id, trackSave, workspace.candidates],
  )

  const clearWarning = useCallback(() => {
    setWarning(null)
  }, [])

  useEffect(() => {
    flushAllPendingChangesRef.current = flushAllPendingChanges
  }, [flushAllPendingChanges])

  useEffect(() => {
    pauseSessionRef.current = pauseSession
  }, [pauseSession])

  useEffect(() => {
    const previousActiveCandidateId = previousActiveCandidateIdRef.current
    previousActiveCandidateIdRef.current = activeCandidateId

    if (
      previousActiveCandidateId &&
      previousActiveCandidateId !== activeCandidateId &&
      (
        pendingDraftsRef.current.has(previousActiveCandidateId) ||
        pendingEnvelopesRef.current.has(previousActiveCandidateId)
      )
    ) {
      void flushPendingChanges(previousActiveCandidateId)
    }
  }, [activeCandidateId, flushPendingChanges])

  useEffect(() => {
    const handleBeforeUnload = () => {
      void flushAllPendingChangesRef.current?.({ keepalive: true, updateState: false })
      void pauseSessionRef.current?.({ keepalive: true, updateState: false })
    }

    window.addEventListener('beforeunload', handleBeforeUnload)
    return () => window.removeEventListener('beforeunload', handleBeforeUnload)
  }, [])

  useEffect(() => {
    mountedRef.current = true

    return () => {
      mountedRef.current = false
      void flushAllPendingChangesRef.current?.({ keepalive: true, updateState: false })
      void pauseSessionRef.current?.({ keepalive: true, updateState: false })
    }
  }, [])

  return {
    debounceMs,
    dirtyFieldKeys,
    isDirty: dirtyFieldKeys.length > 0,
    hasPendingEdits: hasQueuedEdits || isSaving,
    isSaving,
    warning,
    queueFieldChange,
    queueFieldChanges,
    flush,
    submitEnvelopeEdit,
    clearWarning,
  }
}
