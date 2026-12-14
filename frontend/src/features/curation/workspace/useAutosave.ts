import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'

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
import { registerQueryClientResetHandler } from '@/lib/queryClientReset'
import { useCurationWorkspaceContext } from './CurationWorkspaceContext'
import {
  applyDraftFieldChangesToWorkspace,
  areDraftFieldValuesEqual,
  mergeEnvelopeFieldPatchIntoWorkspace,
  mergeSavedDraftIntoWorkspace,
  replaceWorkspaceSession,
  resolveEnvelopeFieldPath,
  restoreDraftFieldInWorkspace,
  updateWorkspaceActiveCandidate,
} from './workspaceState'

const DEFAULT_AUTOSAVE_DEBOUNCE_MS = 2_500
const DEFAULT_DRAFT_AUTOSAVE_MAX_ATTEMPTS = 2
const DEFAULT_DRAFT_AUTOSAVE_RETRY_DELAY_MS = 0

export const CONFLICT_DECISION_REQUIRED_WARNING =
  'Another edit changed this field on the server. Review the latest value and choose Keep my value or Discard my edit.'

export const DRAFT_CONFLICT_REFRESH_FAILED_WARNING =
  'This draft changed on the server, but the latest version could not be loaded. Your local edits remain held back; retry to refresh before deciding.'

export const ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING =
  'This envelope changed on the server, but the latest revision could not be loaded. Your local edits remain held back; retry to refresh before deciding.'

const CONFLICT_ONLY_WARNINGS = new Set<string>([
  CONFLICT_DECISION_REQUIRED_WARNING,
  DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
  ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING,
  'Autosave could not reach the server. Your conflicted edit remains held back and can be confirmed again.',
  'Autosave could not patch the envelope field. Your conflicted edit remains held back and can be confirmed again.',
  'Could not load the server version to discard this edit. Retry when connected.',
  'Could not load the server revision to discard this edit. Retry when connected.',
])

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

let nextConflictDecisionTokenValue = 1
function allocateDecisionToken(): number {
  const token = nextConflictDecisionTokenValue
  nextConflictDecisionTokenValue += 1
  return token
}

let nextLocalEditSeqValue = 1
function allocateEditSeq(): number {
  const seq = nextLocalEditSeqValue
  nextLocalEditSeqValue += 1
  return seq
}

let nextMountIdValue = 1
function allocateMountId(): number {
  const id = nextMountIdValue
  nextMountIdValue += 1
  return id
}

function resolvedFieldKey(candidateId: string, fieldKey: string): string {
  return `${candidateId}::${fieldKey}`
}

interface PendingDraftAutosave {
  sessionId: string
  candidateId: string
  draftId: string
  expectedVersion: number | null
  fieldChanges: Map<string, CurationDraftFieldChange>
  beforeValues: Map<string, unknown>
  editSeqs?: Map<string, number>
  fieldExpectedVersions?: Map<string, number | null>
}

interface ConflictedDraftFieldEntry {
  fieldKey: string
  change: CurationDraftFieldChange
  originalBefore: unknown
  serverValue: unknown
  serverSeedValue: unknown
  serverDirty: boolean
  serverStaleValidation: boolean
  needsRefresh: boolean
  requiresConfirmation: boolean
  forcedRequiresConfirmation?: boolean
  initialPreconditionVersion?: number | null
  stagedExpectedVersion: number | null
  decisionToken: number
  editSeq: number
}

interface ConflictedDraftAutosave {
  sessionId: string
  candidateId: string
  draftId: string
  expectedVersion: number | null
  fields: Map<string, ConflictedDraftFieldEntry>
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
  editSeq?: number
}

interface PendingEnvelopeAutosave {
  sessionId: string
  candidateId: string
  envelopeId: string
  objectId: string
  expectedRevision: number
  fieldPatches: Map<string, PendingEnvelopeFieldPatch>
}

interface ConflictedEnvelopeFieldEntry {
  fieldKey: string
  fieldPath: string
  patch: PendingEnvelopeFieldPatch
  originalBefore: unknown
  serverValue: unknown
  serverSeedValue: unknown
  serverDirty: boolean
  serverStaleValidation: boolean
  needsRefresh: boolean
  requiresConfirmation: boolean
  forcedRequiresConfirmation?: boolean
  initialPreconditionEnvelopeId?: string
  initialPreconditionRevision?: number
  stagedExpectedRevision: number
  decisionToken: number
  editSeq: number
}

interface ConflictedEnvelopeAutosave {
  sessionId: string
  candidateId: string
  envelopeId: string
  objectId: string
  expectedRevision: number
  fields: Map<string, ConflictedEnvelopeFieldEntry>
}

export interface AutosaveFieldConflict {
  candidateId: string
  fieldKey: string
  fieldPath: string | null
  persistenceKind: 'draft' | 'envelope'
  localValue: unknown
  serverValue: unknown
  needsRefresh: boolean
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

interface HubTrackedField {
  candidateId: string
  fieldKey: string
  editSeq: number
}

interface CommittedPredecessorField {
  candidateId: string
  fieldKey: string
  committedValue: unknown
  previousVersion: number | null
  nextVersion: number | null
  envelopeId: string | null
  previousRevision: number | null
  nextRevision: number | null
  editSeq: number | undefined
}

interface AuthoritativeWorkspaceDeliveryOptions {
  fromCompletedSave?: boolean
  fromRejectedRefresh?: boolean
  committedFields?: CommittedPredecessorField[]
  authoritativeCandidateIds?: Set<string>
}

interface FlushOptions {
  keepalive?: boolean
  updateState?: boolean
  trackedFields?: HubTrackedField[]
}

export interface UseAutosaveOptions {
  debounceMs?: number
}

interface PersistedSessionConflicts {
  sessionId: string
  drafts: Map<string, ConflictedDraftAutosave>
  envelopes: Map<string, ConflictedEnvelopeAutosave>
  pendingDrafts?: Map<string, PendingDraftAutosave>
  pendingEnvelopes?: Map<string, PendingEnvelopeAutosave>
  draftVersions: Map<string, number | null>
  envelopeRevisions: Map<string, number>
  warning: string | null
  pendingWarning?: string | null
}

interface FieldRestoreSnapshot {
  value: unknown
  seedValue?: unknown
  dirty: boolean
  staleValidation: boolean
  version?: number | null
  envelopeId?: string
  revision?: number
}

interface PredecessorFieldResolution {
  sessionId: string
  candidateId: string
  fieldKey: string
  persistenceKind: 'draft' | 'envelope'
  resolvedEditSeq: number
  authoritativeWorkspace?: CurationWorkspace
  draftResponse?: Awaited<ReturnType<typeof autosaveCurationCandidateDraft>>
  envelopeResponse?: CurationEnvelopeFieldPatchResponse
  restoreValues?: FieldRestoreSnapshot
  staleRestoreSnapshot?: FieldRestoreSnapshot
}

interface SessionConflictListener {
  mountId: number
  onPredecessorDraftConflict: (
    candidateId: string,
    draftConflict: ConflictedDraftAutosave,
  ) => void
  onPredecessorEnvelopeConflict: (
    candidateId: string,
    envelopeConflict: ConflictedEnvelopeAutosave,
  ) => void
  onPredecessorPendingDraft: (
    candidateId: string,
    pendingDraft: PendingDraftAutosave,
    warningMessage: string | null,
  ) => void
  onPredecessorPendingEnvelope: (
    candidateId: string,
    pendingEnvelope: PendingEnvelopeAutosave,
    warningMessage: string | null,
  ) => void
  onPredecessorAuthoritativeWorkspace: (
    authoritativeWorkspace: CurationWorkspace,
    options?: AuthoritativeWorkspaceDeliveryOptions,
  ) => void
  onPredecessorEnvelopeFieldRejected: (
    sessionId: string,
    candidateId: string,
    fieldKey: string,
    maxEditSeq: number | undefined,
    warningMessage: string,
    restoreSnapshot?: FieldRestoreSnapshot,
    authoritativeCandidate?: CurationCandidate,
  ) => void
  onPredecessorRefreshFailed: (warningMessage: string) => void
  onPredecessorFieldResolved: (resolution: PredecessorFieldResolution) => void
  onHubInFlightChanged: () => void
}

interface BufferedEnvelopeRejection {
  sessionId: string
  candidateId: string
  fieldKey: string
  maxEditSeq?: number
  warningMessage: string
  restoreSnapshot?: FieldRestoreSnapshot
  authoritativeCandidate?: CurationCandidate
}

interface AuthoritativeFieldBaseline {
  version: number | null
  envelopeId: string | null
  revision: number | null
  value: unknown
  editSeq: number
}

interface HubInFlightOperation {
  mountId: number
  promise: Promise<boolean>
  fields?: HubTrackedField[]
}

interface OptimisticFieldSnapshot {
  version: number | null
  envelopeId: string | null
  revision: number | null
  value: unknown
  dirty: boolean
  staleValidation: boolean
}

interface SessionAutosaveHub {
  activeOwnerId: number
  activeListener: SessionConflictListener | null
  workspaceCacheRemoved: boolean
  persisted: PersistedSessionConflicts | null
  resolvedFieldSeqs: Map<string, number>
  rejectedPendingFieldSeqs: Map<string, number>
  pendingDiscardSeqs: Map<string, Set<number>>
  pendingResolutions: PredecessorFieldResolution[]
  pendingEnvelopeRejections: BufferedEnvelopeRejection[]
  pendingAuthoritativeWorkspace: CurationWorkspace | null
  pendingAuthoritativeCandidateIds: Set<string> | null
  pendingCommittedFields: CommittedPredecessorField[]
  committedFieldTransitions: Map<string, CommittedPredecessorField>
  authoritativeFieldBaselines: Map<string, AuthoritativeFieldBaseline>
  optimisticFields: Map<string, OptimisticFieldSnapshot>
  inFlightOperations: Set<HubInFlightOperation>
}

interface ClientAutosaveHubRegistry {
  bySession: Map<string, SessionAutosaveHub>
  unsubscribeQueryCache: (() => void) | null
}

// Preserves unresolved conflict ownership and session-level operation handoff
// across SPA unmounts/remounts, scoped by (queryClient, sessionId) so a
// remounted hook supersedes an unmounted hook's in-flight retries and receives
// late 409 conflicts or authoritative refreshes live without resurrecting discards.
const sessionHubRegistriesByQueryClient = new WeakMap<QueryClient, ClientAutosaveHubRegistry>()
const minValidMountIdByQueryClient = new WeakMap<QueryClient, number>()

function isResetMount(queryClient: QueryClient, mountId: number): boolean {
  return mountId < (minValidMountIdByQueryClient.get(queryClient) ?? 0)
}

function isSessionHubSettled(hub: SessionAutosaveHub): boolean {
  return (
    hub.activeListener === null
    && hub.inFlightOperations.size === 0
    && hub.pendingDiscardSeqs.size === 0
    && hub.persisted === null
    && hub.pendingResolutions.length === 0
    && hub.pendingEnvelopeRejections.length === 0
    && hub.pendingAuthoritativeWorkspace === null
    && hub.pendingCommittedFields.length === 0
  )
}

function deleteSessionHub(queryClient: QueryClient, sessionId: string): void {
  const registry = sessionHubRegistriesByQueryClient.get(queryClient)
  if (!registry) {
    return
  }
  registry.bySession.delete(sessionId)
  if (registry.bySession.size === 0) {
    registry.unsubscribeQueryCache?.()
    registry.unsubscribeQueryCache = null
    sessionHubRegistriesByQueryClient.delete(queryClient)
  }
}

function evictSessionHubIfSettled(queryClient: QueryClient, sessionId: string): void {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return
  }
  if (
    hub.workspaceCacheRemoved
    && hub.activeListener === null
    && hub.inFlightOperations.size === 0
    && hub.pendingDiscardSeqs.size === 0
    && hub.persisted === null
  ) {
    hub.pendingResolutions.length = 0
    hub.pendingEnvelopeRejections.length = 0
    hub.pendingAuthoritativeWorkspace = null
    hub.pendingAuthoritativeCandidateIds = null
    hub.pendingCommittedFields.length = 0
  }
  if (!isSessionHubSettled(hub)) {
    return
  }
  deleteSessionHub(queryClient, sessionId)
}

/**
 * Clears all retained autosave session hubs for a QueryClient (for example on
 * user logout or identity switch) and invalidates any still-in-flight mounts
 * created before the reset so late responses cannot repopulate state.
 */
export function clearAutosaveSessionHubs(queryClient: QueryClient): void {
  minValidMountIdByQueryClient.set(queryClient, nextMountIdValue)
  const registry = sessionHubRegistriesByQueryClient.get(queryClient)
  if (!registry) {
    return
  }
  registry.unsubscribeQueryCache?.()
  registry.unsubscribeQueryCache = null
  registry.bySession.clear()
  sessionHubRegistriesByQueryClient.delete(queryClient)
}

registerQueryClientResetHandler(clearAutosaveSessionHubs)

export function getRetainedAutosaveSessionIds(queryClient: QueryClient): string[] {
  const registry = sessionHubRegistriesByQueryClient.get(queryClient)
  return registry ? Array.from(registry.bySession.keys()) : []
}

function getOrCreateSessionHub(
  queryClient: QueryClient,
  sessionId: string,
): SessionAutosaveHub {
  let registry = sessionHubRegistriesByQueryClient.get(queryClient)
  if (!registry) {
    const bySession = new Map<string, SessionAutosaveHub>()
    const unsubscribeQueryCache = queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== 'removed' && event.type !== 'added' && event.type !== 'updated') {
        return
      }
      const queryKey = event.query.queryKey
      if (
        !Array.isArray(queryKey)
        || queryKey[0] !== 'curation-workspace'
        || typeof queryKey[1] !== 'string'
      ) {
        return
      }
      const targetSessionId = queryKey[1]
      const hub = getSessionHub(queryClient, targetSessionId)
      if (!hub) {
        return
      }
      if (event.type === 'added' || event.type === 'updated') {
        hub.workspaceCacheRemoved = false
        return
      }
      hub.workspaceCacheRemoved = true
      evictSessionHubIfSettled(queryClient, targetSessionId)
    })
    registry = { bySession, unsubscribeQueryCache }
    sessionHubRegistriesByQueryClient.set(queryClient, registry)
  }
  let hub = registry.bySession.get(sessionId)
  if (!hub) {
    hub = {
      activeOwnerId: 0,
      activeListener: null,
      workspaceCacheRemoved: false,
      persisted: null,
      resolvedFieldSeqs: new Map<string, number>(),
      rejectedPendingFieldSeqs: new Map<string, number>(),
      pendingDiscardSeqs: new Map<string, Set<number>>(),
      pendingResolutions: [],
      pendingEnvelopeRejections: [],
      pendingAuthoritativeWorkspace: null,
      pendingAuthoritativeCandidateIds: null,
      pendingCommittedFields: [],
      committedFieldTransitions: new Map<string, CommittedPredecessorField>(),
      authoritativeFieldBaselines: new Map<string, AuthoritativeFieldBaseline>(),
      optimisticFields: new Map<string, OptimisticFieldSnapshot>(),
      inFlightOperations: new Set<HubInFlightOperation>(),
    }
    registry.bySession.set(sessionId, hub)
  }
  return hub
}

function getAuthoritativeFieldBaseline(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  precondition:
    | { kind: 'draft'; version: number | null }
    | { kind: 'envelope'; envelopeId: string; revision: number },
): { found: true; value: unknown } | { found: false } {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return { found: false }
  }
  const existing = hub.authoritativeFieldBaselines.get(resolvedFieldKey(candidateId, fieldKey))
  if (!existing) {
    return { found: false }
  }
  if (precondition.kind === 'draft') {
    if (existing.envelopeId === null && existing.version === precondition.version) {
      return { found: true, value: existing.value }
    }
    return { found: false }
  }
  if (
    existing.envelopeId === precondition.envelopeId
    && existing.revision === precondition.revision
  ) {
    return { found: true, value: existing.value }
  }
  return { found: false }
}

function recordAuthoritativeFieldBaseline(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  precondition:
    | { kind: 'draft'; version: number | null }
    | { kind: 'envelope'; envelopeId: string; revision: number },
  value: unknown,
  editSeq = 0,
): void {
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  const key = resolvedFieldKey(candidateId, fieldKey)
  const existing = hub.authoritativeFieldBaselines.get(key)
  if (precondition.kind === 'draft') {
    if (existing && existing.envelopeId === null) {
      if (existing.version === precondition.version) {
        if (editSeq > existing.editSeq) {
          hub.authoritativeFieldBaselines.set(key, { ...existing, editSeq })
        }
        return
      }
      if (
        existing.version !== null
        && precondition.version !== null
        && existing.version > precondition.version
      ) {
        return
      }
    }
    hub.authoritativeFieldBaselines.set(key, {
      version: precondition.version,
      envelopeId: null,
      revision: null,
      value,
      editSeq,
    })
    return
  }
  if (existing && existing.envelopeId === precondition.envelopeId) {
    if (existing.revision === precondition.revision) {
      if (editSeq > existing.editSeq) {
        hub.authoritativeFieldBaselines.set(key, { ...existing, editSeq })
      }
      return
    }
    if (existing.revision !== null && existing.revision > precondition.revision) {
      return
    }
  }
  hub.authoritativeFieldBaselines.set(key, {
    version: null,
    envelopeId: precondition.envelopeId,
    revision: precondition.revision,
    value,
    editSeq,
  })
}

function recordCommittedFieldTransitions(
  queryClient: QueryClient,
  sessionId: string,
  committedFields: CommittedPredecessorField[] | undefined,
): void {
  if (!committedFields || committedFields.length === 0) {
    return
  }
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  for (const cf of committedFields) {
    const key = resolvedFieldKey(cf.candidateId, cf.fieldKey)
    const existing = hub.committedFieldTransitions.get(key)
    // Keep the single latest committed transition per edited field without regressing
    // to an older version/revision (once a newer transition exists, older single-step
    // transitions cannot match any future authoritative snapshot).
    if (existing) {
      if (
        cf.envelopeId === null
        && existing.envelopeId === null
        && existing.nextVersion !== null
        && cf.nextVersion !== null
        && cf.nextVersion < existing.nextVersion
      ) {
        continue
      }
      if (
        cf.envelopeId !== null
        && existing.envelopeId === cf.envelopeId
        && existing.nextRevision !== null
        && cf.nextRevision !== null
        && cf.nextRevision < existing.nextRevision
      ) {
        continue
      }
    }
    hub.committedFieldTransitions.set(key, cf)
  }
}

function matchesOwnCommittedDraftTransition(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  fromVersion: number | null,
  toVersion: number | null,
  serverValue: unknown,
  entryEditSeq: number,
): boolean {
  if (fromVersion === null || toVersion === null) {
    return false
  }
  const hub = getSessionHub(queryClient, sessionId)
  const cf = hub?.committedFieldTransitions.get(resolvedFieldKey(candidateId, fieldKey))
  if (!cf) {
    return false
  }
  return (
    cf.envelopeId === null
    && cf.previousVersion === fromVersion
    && cf.nextVersion === toVersion
    && (cf.editSeq === undefined || cf.editSeq < entryEditSeq)
    && areDraftFieldValuesEqual(serverValue, cf.committedValue)
  )
}

function matchesOwnCommittedEnvelopeTransition(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  envelopeId: string,
  fromRevision: number,
  toRevision: number,
  serverValue: unknown,
  entryEditSeq: number,
): boolean {
  const hub = getSessionHub(queryClient, sessionId)
  const cf = hub?.committedFieldTransitions.get(resolvedFieldKey(candidateId, fieldKey))
  if (!cf) {
    return false
  }
  return (
    cf.envelopeId === envelopeId
    && cf.previousRevision === fromRevision
    && cf.nextRevision === toRevision
    && (cf.editSeq === undefined || cf.editSeq < entryEditSeq)
    && areDraftFieldValuesEqual(serverValue, cf.committedValue)
  )
}

function isHubOperationRelevant(hub: SessionAutosaveHub, op: HubInFlightOperation): boolean {
  if (!op.fields || op.fields.length === 0) {
    return true
  }
  return op.fields.some(
    (field) =>
      field.editSeq === 0
      || field.editSeq
        > (hub.resolvedFieldSeqs.get(resolvedFieldKey(field.candidateId, field.fieldKey)) ?? 0),
  )
}

function hasRejectedHubOperationField(hub: SessionAutosaveHub, op: HubInFlightOperation): boolean {
  if (!op.fields || op.fields.length === 0) {
    return false
  }
  return op.fields.some((field) => {
    const key = resolvedFieldKey(field.candidateId, field.fieldKey)
    const resolvedSeq = hub.resolvedFieldSeqs.get(key) ?? 0
    if (field.editSeq > 0 && field.editSeq <= resolvedSeq) {
      return false
    }
    const rejectedSeq = hub.rejectedPendingFieldSeqs.get(key) ?? 0
    return field.editSeq > 0 && field.editSeq <= rejectedSeq
  })
}

function appendTrackedFieldsToHubOperation(
  queryClient: QueryClient,
  sessionId: string,
  mountId: number,
  trackedFields: HubTrackedField[] | undefined,
  fields: HubTrackedField[],
): void {
  if (!trackedFields || fields.length === 0) {
    return
  }
  let added = false
  for (const field of fields) {
    const alreadyTracked = trackedFields.some(
      (existing) =>
        existing.candidateId === field.candidateId
        && existing.fieldKey === field.fieldKey
        && existing.editSeq === field.editSeq,
    )
    if (!alreadyTracked) {
      trackedFields.push(field)
      added = true
    }
  }
  if (added) {
    const hub = getSessionHub(queryClient, sessionId)
    if (hub?.activeListener && hub.activeListener.mountId !== mountId) {
      hub.activeListener.onHubInFlightChanged()
    }
  }
}

function hasPredecessorHubInFlight(
  queryClient: QueryClient,
  sessionId: string,
  mountId: number,
): boolean {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return false
  }
  for (const op of hub.inFlightOperations) {
    if (op.mountId < mountId && isHubOperationRelevant(hub, op)) {
      return true
    }
  }
  return false
}

function getSessionHub(
  queryClient: QueryClient,
  sessionId: string,
): SessionAutosaveHub | null {
  return sessionHubRegistriesByQueryClient.get(queryClient)?.bySession.get(sessionId) ?? null
}

function isSupersededSessionOwner(
  queryClient: QueryClient,
  sessionId: string,
  mountId: number,
): boolean {
  const hub = getSessionHub(queryClient, sessionId)
  return Boolean(hub && hub.activeOwnerId !== 0 && hub.activeOwnerId !== mountId)
}

function recordResolvedFieldSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  editSeq: number,
): void {
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  const key = resolvedFieldKey(candidateId, fieldKey)
  hub.resolvedFieldSeqs.set(key, Math.max(hub.resolvedFieldSeqs.get(key) ?? 0, editSeq))
  const existingBaseline = hub.authoritativeFieldBaselines.get(key)
  if (existingBaseline && existingBaseline.editSeq <= editSeq) {
    hub.authoritativeFieldBaselines.delete(key)
  }
  hub.activeListener?.onHubInFlightChanged()
}

function getResolvedFieldSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
): number {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return 0
  }
  return hub.resolvedFieldSeqs.get(resolvedFieldKey(candidateId, fieldKey)) ?? 0
}

function recordRejectedPendingFieldSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  editSeq: number,
): void {
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  const key = resolvedFieldKey(candidateId, fieldKey)
  hub.rejectedPendingFieldSeqs.set(key, Math.max(hub.rejectedPendingFieldSeqs.get(key) ?? 0, editSeq))
}

function getRejectedPendingFieldSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
): number {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return 0
  }
  return hub.rejectedPendingFieldSeqs.get(resolvedFieldKey(candidateId, fieldKey)) ?? 0
}

function addPendingDiscardSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  editSeq: number,
): void {
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  const key = resolvedFieldKey(candidateId, fieldKey)
  let seqs = hub.pendingDiscardSeqs.get(key)
  if (!seqs) {
    seqs = new Set<number>()
    hub.pendingDiscardSeqs.set(key, seqs)
  }
  seqs.add(editSeq)
}

function removePendingDiscardSeq(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  editSeq: number,
): void {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return
  }
  const key = resolvedFieldKey(candidateId, fieldKey)
  const seqs = hub.pendingDiscardSeqs.get(key)
  if (!seqs) {
    return
  }
  seqs.delete(editSeq)
  if (seqs.size === 0) {
    hub.pendingDiscardSeqs.delete(key)
    evictSessionHubIfSettled(queryClient, sessionId)
  }
}

function isFieldDiscardPending(
  queryClient: QueryClient,
  sessionId: string,
  candidateId: string,
  fieldKey: string,
  editSeq: number,
): boolean {
  const hub = getSessionHub(queryClient, sessionId)
  if (!hub) {
    return false
  }
  const seqs = hub.pendingDiscardSeqs.get(resolvedFieldKey(candidateId, fieldKey))
  if (!seqs) {
    return false
  }
  for (const pendingSeq of seqs) {
    if (editSeq <= pendingSeq) {
      return true
    }
  }
  return false
}

function getCachedWorkspace(
  queryClient: QueryClient,
  sessionId: string,
): CurationWorkspace | undefined {
  const cached = queryClient.getQueryData<CurationWorkspace>(['curation-workspace', sessionId])
  return cached && cached.session?.session_id === sessionId ? cached : undefined
}

function extractFieldRestoreSnapshot(
  workspace: CurationWorkspace | undefined,
  candidateId: string,
  fieldKey: string,
): FieldRestoreSnapshot | null {
  if (!workspace) {
    return null
  }
  const candidate = workspace.candidates.find((c) => c.candidate_id === candidateId)
  const field = candidate ? findCandidateField(candidate, fieldKey) : null
  if (!candidate || !field) {
    return null
  }
  return {
    value: field.value ?? null,
    seedValue: field.seed_value ?? null,
    dirty: field.dirty,
    staleValidation: field.stale_validation,
    version: candidate.draft.version ?? null,
    ...(candidate.projection_ref
      ? {
          envelopeId: candidate.projection_ref.envelope_id,
          revision: candidate.projection_ref.envelope_revision,
        }
      : {}),
  }
}

function isSnapshotStaleForCandidate(
  snapshot: FieldRestoreSnapshot,
  candidate: CurationCandidate | undefined,
  persistenceKind: 'draft' | 'envelope',
): boolean {
  if (!candidate) {
    return false
  }
  if (persistenceKind === 'draft') {
    const candidateVersion = candidate.draft.version ?? null
    if (candidateVersion === null) {
      return false
    }
    return (
      snapshot.version === undefined
      || snapshot.version === null
      || snapshot.version < candidateVersion
    )
  }
  const projection = candidate.projection_ref
  if (!projection) {
    return false
  }
  if (snapshot.envelopeId !== undefined && snapshot.envelopeId !== projection.envelope_id) {
    return true
  }
  return snapshot.revision === undefined || snapshot.revision < projection.envelope_revision
}

function pickFresherSnapshot(
  a: FieldRestoreSnapshot | null,
  b: FieldRestoreSnapshot | null,
  persistenceKind: 'draft' | 'envelope',
): FieldRestoreSnapshot | null {
  if (!a) {
    return b
  }
  if (!b) {
    return a
  }
  if (persistenceKind === 'draft') {
    const aVer = a.version ?? null
    const bVer = b.version ?? null
    if (aVer !== null && bVer !== null) {
      return bVer > aVer ? b : a
    }
    return aVer !== null ? a : b
  }
  if (a.revision !== undefined && b.revision !== undefined) {
    return b.revision > a.revision ? b : a
  }
  return a.revision !== undefined ? a : b
}

function selectFreshFieldRestoreSnapshot(
  candidateSnapshot: FieldRestoreSnapshot | null,
  cachedWorkspace: CurationWorkspace | undefined,
  candidateId: string,
  fieldKey: string,
  persistenceKind: 'draft' | 'envelope',
): FieldRestoreSnapshot | null {
  const cachedCandidate = cachedWorkspace?.candidates.find((c) => c.candidate_id === candidateId)
  const cachedSnapshot = extractFieldRestoreSnapshot(cachedWorkspace, candidateId, fieldKey)
  if (!candidateSnapshot) {
    return cachedSnapshot
  }
  if (
    cachedSnapshot
    && cachedCandidate
    && isSnapshotStaleForCandidate(candidateSnapshot, cachedCandidate, persistenceKind)
  ) {
    return cachedSnapshot
  }
  return candidateSnapshot
}

function restoreFieldIfNotStale(
  current: CurationWorkspace,
  candidateId: string,
  fieldKey: string,
  snapshot: FieldRestoreSnapshot,
  persistenceKind: 'draft' | 'envelope',
): CurationWorkspace {
  const candidate = current.candidates.find((c) => c.candidate_id === candidateId)
  if (isSnapshotStaleForCandidate(snapshot, candidate, persistenceKind)) {
    return current
  }
  return restoreDraftFieldInWorkspace(current, candidateId, fieldKey, snapshot)
}

function bufferEnvelopeRejectionInHub(
  hub: SessionAutosaveHub,
  rejection: BufferedEnvelopeRejection,
): void {
  const existingIdx = hub.pendingEnvelopeRejections.findIndex(
    (item) =>
      item.sessionId === rejection.sessionId
      && item.candidateId === rejection.candidateId
      && item.fieldKey === rejection.fieldKey,
  )
  if (existingIdx >= 0) {
    const existing = hub.pendingEnvelopeRejections[existingIdx]
    const existingSeq = existing.maxEditSeq ?? 0
    const incomingSeq = rejection.maxEditSeq ?? 0
    if (incomingSeq < existingSeq) {
      return
    }
    hub.pendingEnvelopeRejections[existingIdx] = {
      ...existing,
      ...rejection,
      restoreSnapshot:
        pickFresherSnapshot(
          existing.restoreSnapshot ?? null,
          rejection.restoreSnapshot ?? null,
          'envelope',
        )
        ?? rejection.restoreSnapshot
        ?? existing.restoreSnapshot,
      authoritativeCandidate:
        rejection.authoritativeCandidate ?? existing.authoritativeCandidate,
    }
    return
  }
  hub.pendingEnvelopeRejections.push(rejection)
}

function isFieldOptimisticOverlay(
  optimisticFields: Map<string, OptimisticFieldSnapshot> | undefined,
  candidate: CurationCandidate,
  fieldKey: string,
  field: ReturnType<typeof findCandidateField>,
): boolean {
  if (!optimisticFields) {
    return false
  }
  const key = resolvedFieldKey(candidate.candidate_id, fieldKey)
  const recorded = optimisticFields.get(key)
  if (!recorded || !field) {
    return false
  }
  const matches =
    recorded.version === (candidate.draft.version ?? null)
    && recorded.envelopeId === (candidate.projection_ref?.envelope_id ?? null)
    && recorded.revision === (candidate.projection_ref?.envelope_revision ?? null)
    && areDraftFieldValuesEqual(recorded.value, field.value ?? null)
    && recorded.dirty === field.dirty
    && recorded.staleValidation === field.stale_validation
  if (!matches) {
    optimisticFields.delete(key)
  }
  return matches
}

function isSameCandidateSnapshot(
  a: CurationCandidate | undefined,
  b: CurationCandidate,
): boolean {
  if (!a) {
    return false
  }
  if (a === b) {
    return true
  }
  if (
    a.candidate_id !== b.candidate_id
    || a.draft.version !== b.draft.version
    || a.draft.draft_id !== b.draft.draft_id
    || a.projection_ref?.envelope_id !== b.projection_ref?.envelope_id
    || a.projection_ref?.envelope_revision !== b.projection_ref?.envelope_revision
    || a.draft.fields.length !== b.draft.fields.length
  ) {
    return false
  }
  for (let j = 0; j < a.draft.fields.length; j += 1) {
    const fa = a.draft.fields[j]
    const fb = b.draft.fields[j]
    if (
      fa.field_key !== fb.field_key
      || !areDraftFieldValuesEqual(fa.value ?? null, fb.value ?? null)
      || fa.dirty !== fb.dirty
      || fa.stale_validation !== fb.stale_validation
    ) {
      return false
    }
  }
  return true
}

function isSameWorkspaceSnapshot(
  a: CurationWorkspace | null,
  b: CurationWorkspace,
): boolean {
  if (!a) {
    return false
  }
  if (a === b) {
    return true
  }
  if (
    a.session.session_id !== b.session.session_id
    || a.session.session_version !== b.session.session_version
    || a.candidates.length !== b.candidates.length
    || a.action_log.length !== b.action_log.length
  ) {
    return false
  }
  for (let i = 0; i < a.candidates.length; i += 1) {
    if (!isSameCandidateSnapshot(a.candidates[i], b.candidates[i])) {
      return false
    }
  }
  return true
}

function advanceDraftConflictFieldsVersion(
  fields: Map<string, ConflictedDraftFieldEntry>,
  nextVersion: number | null,
): Map<string, ConflictedDraftFieldEntry> {
  const updated = new Map<string, ConflictedDraftFieldEntry>()
  for (const [key, entry] of fields.entries()) {
    if (entry.needsRefresh) {
      updated.set(key, entry)
      continue
    }
    const nextEntryVersion =
      entry.stagedExpectedVersion !== null && nextVersion !== null
        ? Math.max(entry.stagedExpectedVersion, nextVersion)
        : (nextVersion ?? entry.stagedExpectedVersion)
    updated.set(key, {
      ...entry,
      stagedExpectedVersion: nextEntryVersion,
    })
  }
  return updated
}

function wouldRegressWorkspace(
  incoming: CurationWorkspace,
  currentWorkspace: CurationWorkspace,
  trackedDraftVersions?: Map<string, number | null>,
  trackedEnvelopeRevisions?: Map<string, number>,
  queryClient?: QueryClient,
): boolean {
  const cachedWorkspace = queryClient
    ? getCachedWorkspace(queryClient, incoming.session.session_id)
    : undefined
  if (
    cachedWorkspace
    && cachedWorkspace !== currentWorkspace
    && wouldRegressWorkspace(incoming, cachedWorkspace, trackedDraftVersions, trackedEnvelopeRevisions)
  ) {
    return true
  }
  const currentCandidatesById = new Map(
    currentWorkspace.candidates.map((candidate) => [candidate.candidate_id, candidate]),
  )
  for (const incomingCandidate of incoming.candidates) {
    const cid = incomingCandidate.candidate_id
    const currentCandidate = currentCandidatesById.get(cid)
    const incomingVersion = incomingCandidate.draft.version
    const currentVersion = currentCandidate?.draft.version ?? null
    const trackedVersion = trackedDraftVersions?.get(cid) ?? null
    if (incomingVersion !== null) {
      if (currentVersion !== null && incomingVersion < currentVersion) {
        return true
      }
      if (trackedVersion !== null && incomingVersion < trackedVersion) {
        return true
      }
    }
    const incomingRef = incomingCandidate.projection_ref
    if (incomingRef) {
      const currentRef = currentCandidate?.projection_ref
      if (
        currentRef
        && currentRef.envelope_id === incomingRef.envelope_id
        && incomingRef.envelope_revision < currentRef.envelope_revision
      ) {
        return true
      }
      const trackedRevision = trackedEnvelopeRevisions?.get(incomingRef.envelope_id)
      if (trackedRevision !== undefined && incomingRef.envelope_revision < trackedRevision) {
        return true
      }
    }
  }
  return false
}

function advancesWorkspaceVersion(
  incoming: CurationWorkspace,
  currentWorkspace: CurationWorkspace,
  trackedDraftVersions?: Map<string, number | null>,
  trackedEnvelopeRevisions?: Map<string, number>,
): boolean {
  const currentCandidatesById = new Map(
    currentWorkspace.candidates.map((candidate) => [candidate.candidate_id, candidate]),
  )
  for (const incomingCandidate of incoming.candidates) {
    const cid = incomingCandidate.candidate_id
    const currentCandidate = currentCandidatesById.get(cid)
    const incomingVersion = incomingCandidate.draft.version
    const currentVersion = currentCandidate?.draft.version ?? null
    const trackedVersion = trackedDraftVersions?.get(cid) ?? null
    if (incomingVersion !== null) {
      const baselineVersion =
        currentVersion !== null && trackedVersion !== null
          ? Math.max(currentVersion, trackedVersion)
          : (currentVersion ?? trackedVersion)
      if (baselineVersion !== null && incomingVersion > baselineVersion) {
        return true
      }
    }
    const incomingRef = incomingCandidate.projection_ref
    if (incomingRef) {
      const currentRef = currentCandidate?.projection_ref
      const currentRevision =
        currentRef && currentRef.envelope_id === incomingRef.envelope_id
          ? currentRef.envelope_revision
          : undefined
      const trackedRevision = trackedEnvelopeRevisions?.get(incomingRef.envelope_id)
      const baselineRevision =
        currentRevision !== undefined && trackedRevision !== undefined
          ? Math.max(currentRevision, trackedRevision)
          : (currentRevision ?? trackedRevision)
      if (baselineRevision !== undefined && incomingRef.envelope_revision > baselineRevision) {
        return true
      }
    }
  }
  return false
}

function mergeAuthoritativeCandidatesIntoWorkspace(
  currentWorkspace: CurationWorkspace,
  incomingWorkspace: CurationWorkspace,
  authoritativeCandidateIds: Set<string> | null | undefined,
): CurationWorkspace {
  if (!authoritativeCandidateIds) {
    return incomingWorkspace
  }
  const incomingById = new Map(
    incomingWorkspace.candidates.map((candidate) => [candidate.candidate_id, candidate]),
  )
  let changed = false
  const nextCandidates = currentWorkspace.candidates.map((existing) => {
    if (!authoritativeCandidateIds.has(existing.candidate_id)) {
      return existing
    }
    const incoming = incomingById.get(existing.candidate_id)
    if (!incoming) {
      return existing
    }
    const existingVersion = existing.draft.version
    const incomingVersion = incoming.draft.version
    if (
      existingVersion !== null
      && incomingVersion !== null
      && incomingVersion < existingVersion
    ) {
      return existing
    }
    if (
      existing.projection_ref
      && incoming.projection_ref
      && existing.projection_ref.envelope_id === incoming.projection_ref.envelope_id
      && incoming.projection_ref.envelope_revision < existing.projection_ref.envelope_revision
    ) {
      return existing
    }
    changed = true
    return incoming
  })
  const existingActionIds = new Set(currentWorkspace.action_log.map((entry) => entry.action_id))
  const newActions = incomingWorkspace.action_log.filter(
    (entry) => !existingActionIds.has(entry.action_id),
  )
  const nextSession =
    (incomingWorkspace.session.session_version ?? 0)
      >= (currentWorkspace.session.session_version ?? 0)
      ? {
          ...currentWorkspace.session,
          session_version: Math.max(
            currentWorkspace.session.session_version ?? 0,
            incomingWorkspace.session.session_version ?? 0,
          ),
        }
      : currentWorkspace.session
  if (!changed && newActions.length === 0 && nextSession === currentWorkspace.session) {
    return currentWorkspace
  }
  return {
    ...currentWorkspace,
    session: nextSession,
    candidates: nextCandidates,
    action_log:
      newActions.length > 0
        ? [...currentWorkspace.action_log, ...newActions]
        : currentWorkspace.action_log,
  }
}

function wouldRegressScopedCandidates(
  incoming: CurationWorkspace,
  currentWorkspace: CurationWorkspace,
  authoritativeCandidateIds: Set<string> | null | undefined,
  trackedDraftVersions?: Map<string, number | null>,
  trackedEnvelopeRevisions?: Map<string, number>,
  queryClient?: QueryClient,
): boolean {
  if (!authoritativeCandidateIds) {
    return wouldRegressWorkspace(
      incoming,
      currentWorkspace,
      trackedDraftVersions,
      trackedEnvelopeRevisions,
      queryClient,
    )
  }
  const scopedIncoming: CurationWorkspace = {
    ...incoming,
    candidates: incoming.candidates.filter((c) => authoritativeCandidateIds.has(c.candidate_id)),
  }
  return wouldRegressWorkspace(
    scopedIncoming,
    currentWorkspace,
    trackedDraftVersions,
    trackedEnvelopeRevisions,
    queryClient,
  )
}

function bufferAuthoritativeWorkspaceInHub(
  hub: SessionAutosaveHub,
  incoming: CurationWorkspace,
  committedFields?: CommittedPredecessorField[],
  authoritativeCandidateIds?: Set<string>,
): void {
  if (committedFields && committedFields.length > 0) {
    hub.pendingCommittedFields.push(...committedFields)
  }
  if (!hub.pendingAuthoritativeWorkspace) {
    hub.pendingAuthoritativeWorkspace = incoming
    hub.pendingAuthoritativeCandidateIds = authoritativeCandidateIds
      ? new Set(authoritativeCandidateIds)
      : null
    return
  }
  if (authoritativeCandidateIds) {
    hub.pendingAuthoritativeWorkspace = mergeAuthoritativeCandidatesIntoWorkspace(
      hub.pendingAuthoritativeWorkspace,
      incoming,
      authoritativeCandidateIds,
    )
    if (hub.pendingAuthoritativeCandidateIds !== null) {
      for (const cid of authoritativeCandidateIds) {
        hub.pendingAuthoritativeCandidateIds.add(cid)
      }
    }
    return
  }
  if (wouldRegressWorkspace(incoming, hub.pendingAuthoritativeWorkspace)) {
    return
  }
  hub.pendingAuthoritativeWorkspace = incoming
  hub.pendingAuthoritativeCandidateIds = null
}

function deliverOrBufferAuthoritativeWorkspace(
  queryClient: QueryClient,
  authoritativeWorkspace: CurationWorkspace,
  senderMountId: number,
  options?: AuthoritativeWorkspaceDeliveryOptions,
): void {
  if (isResetMount(queryClient, senderMountId)) {
    return
  }
  const hub = getOrCreateSessionHub(queryClient, authoritativeWorkspace.session.session_id)
  if (
    options?.fromCompletedSave
    && options.committedFields
    && options.committedFields.length > 0
    && isSupersededSessionOwner(queryClient, authoritativeWorkspace.session.session_id, senderMountId)
    && options.committedFields.every((cf) => {
      const existing = hub.committedFieldTransitions.get(resolvedFieldKey(cf.candidateId, cf.fieldKey))
      if (!existing) {
        return false
      }
      if (cf.envelopeId === null && existing.envelopeId === null) {
        return (
          existing.nextVersion !== null
          && cf.nextVersion !== null
          && existing.nextVersion > cf.nextVersion
        )
      }
      if (cf.envelopeId !== null && existing.envelopeId === cf.envelopeId) {
        return (
          existing.nextRevision !== null
          && cf.nextRevision !== null
          && existing.nextRevision > cf.nextRevision
        )
      }
      return false
    })
  ) {
    return
  }
  if (options?.committedFields && options.committedFields.length > 0) {
    recordCommittedFieldTransitions(
      queryClient,
      authoritativeWorkspace.session.session_id,
      options.committedFields,
    )
  }
  if (hub.activeListener && hub.activeListener.mountId !== senderMountId) {
    hub.activeListener.onPredecessorAuthoritativeWorkspace(authoritativeWorkspace, options)
    return
  }
  bufferAuthoritativeWorkspaceInHub(
    hub,
    authoritativeWorkspace,
    options?.committedFields,
    options?.authoritativeCandidateIds,
  )
}

function clonePendingDraftsMap(
  source: Map<string, PendingDraftAutosave>,
): Map<string, PendingDraftAutosave> {
  const copy = new Map<string, PendingDraftAutosave>()
  for (const [candidateId, pending] of source.entries()) {
    if (pending.fieldChanges.size === 0) {
      continue
    }
    copy.set(candidateId, {
      ...pending,
      fieldChanges: new Map(
        Array.from(pending.fieldChanges.entries()).map(([k, v]) => [k, { ...v }]),
      ),
      beforeValues: new Map(pending.beforeValues),
      editSeqs: new Map(pending.editSeqs ?? []),
      fieldExpectedVersions: new Map(pending.fieldExpectedVersions ?? []),
    })
  }
  return copy
}

function clonePendingEnvelopesMap(
  source: Map<string, PendingEnvelopeAutosave>,
): Map<string, PendingEnvelopeAutosave> {
  const copy = new Map<string, PendingEnvelopeAutosave>()
  for (const [candidateId, pending] of source.entries()) {
    if (pending.fieldPatches.size === 0) {
      continue
    }
    copy.set(candidateId, {
      ...pending,
      fieldPatches: new Map(
        Array.from(pending.fieldPatches.entries()).map(([k, v]) => [k, { ...v }]),
      ),
    })
  }
  return copy
}

function readPersistedConflicts(
  queryClient: QueryClient,
  sessionId: string,
): PersistedSessionConflicts | null {
  const hub = getSessionHub(queryClient, sessionId)
  return hub?.persisted && hub.persisted.sessionId === sessionId ? hub.persisted : null
}

function writePersistedConflicts(
  queryClient: QueryClient,
  sessionId: string,
  snapshot: PersistedSessionConflicts | null,
  mountId?: number,
): void {
  if (
    mountId !== undefined
    && (isResetMount(queryClient, mountId) || isSupersededSessionOwner(queryClient, sessionId, mountId))
  ) {
    return
  }
  if (snapshot === null) {
    const hub = getSessionHub(queryClient, sessionId)
    if (!hub) {
      return
    }
    hub.persisted = null
    evictSessionHubIfSettled(queryClient, sessionId)
    return
  }
  const hub = getOrCreateSessionHub(queryClient, sessionId)
  hub.persisted = snapshot
}

function mergeDraftConflictIntoHubPersisted(
  hub: SessionAutosaveHub,
  sessionId: string,
  candidateId: string,
  incoming: ConflictedDraftAutosave,
): void {
  const base: PersistedSessionConflicts = hub.persisted ?? {
    sessionId,
    drafts: new Map<string, ConflictedDraftAutosave>(),
    envelopes: new Map<string, ConflictedEnvelopeAutosave>(),
    draftVersions: new Map<string, number | null>(),
    envelopeRevisions: new Map<string, number>(),
    warning: CONFLICT_DECISION_REQUIRED_WARNING,
  }
  const existing = base.drafts.get(candidateId)
  const mergedFields = new Map(existing?.fields ?? [])
  let added = false
  for (const [fieldKey, entry] of incoming.fields.entries()) {
    const resolvedSeq = hub.resolvedFieldSeqs.get(resolvedFieldKey(candidateId, fieldKey)) ?? 0
    if (entry.editSeq <= resolvedSeq) {
      continue
    }
    const persistedPending = base.pendingDrafts?.get(candidateId)
    const hasPendingField = Boolean(persistedPending && persistedPending.fieldChanges.has(fieldKey))
    const pendingSeq = hasPendingField ? persistedPending?.editSeqs?.get(fieldKey) : undefined
    const pendingVersion = hasPendingField
      ? (persistedPending?.fieldExpectedVersions?.get(fieldKey) ?? persistedPending?.expectedVersion ?? null)
      : null
    const sameStalePrecondition = Boolean(
      hasPendingField
      && entry.stagedExpectedVersion !== null
      && pendingVersion !== null
      && pendingVersion <= entry.stagedExpectedVersion,
    )
    const pendingMatchesStale = Boolean(
      hasPendingField
      && (pendingSeq === undefined || pendingSeq <= entry.editSeq || sameStalePrecondition),
    )
    const effectiveEditSeq = Math.max(
      entry.editSeq,
      sameStalePrecondition && pendingSeq !== undefined ? pendingSeq : 0,
    )
    const prunePersistedPendingField = () => {
      if (!persistedPending || !pendingMatchesStale) {
        return
      }
      persistedPending.fieldChanges.delete(fieldKey)
      persistedPending.beforeValues.delete(fieldKey)
      persistedPending.editSeqs?.delete(fieldKey)
      persistedPending.fieldExpectedVersions?.delete(fieldKey)
      if (persistedPending.fieldChanges.size === 0) {
        base.pendingDrafts?.delete(candidateId)
      }
    }
    const prior = mergedFields.get(fieldKey)
    if (prior && prior.editSeq > effectiveEditSeq) {
      prunePersistedPendingField()
      if (entry.requiresConfirmation && !prior.requiresConfirmation) {
        mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
        added = true
      }
      continue
    }
    if (
      prior
      && prior.editSeq === effectiveEditSeq
      && !prior.needsRefresh
      && entry.needsRefresh
    ) {
      // Never downgrade an already-reconciled decision-required conflict with a stale duplicate 409.
      prunePersistedPendingField()
      mergedFields.set(fieldKey, {
        ...prior,
        requiresConfirmation: prior.requiresConfirmation || entry.requiresConfirmation,
      })
      added = true
      continue
    }
    let nextEntry: ConflictedDraftFieldEntry = {
      ...entry,
      change: { ...entry.change },
      requiresConfirmation: Boolean(prior?.requiresConfirmation) || entry.requiresConfirmation,
      forcedRequiresConfirmation:
        Boolean(prior?.forcedRequiresConfirmation) || Boolean(entry.forcedRequiresConfirmation),
    }
    // Transfer out of persisted pendingDrafts if the same/older edit was queued there,
    // OR if a newer edit is still based on the same stale precondition (retaining the newer value).
    if (persistedPending && pendingMatchesStale) {
      if (pendingSeq !== undefined && pendingSeq > nextEntry.editSeq) {
        const newerChange = persistedPending.fieldChanges.get(fieldKey)!
        // Preserve entry.originalBefore (the authoritative baseline from the 409)
        // instead of adopting an unverified optimistic cached before value.
        nextEntry = {
          ...nextEntry,
          change: { ...newerChange },
          editSeq: pendingSeq,
        }
      }
      prunePersistedPendingField()
    }
    mergedFields.set(fieldKey, nextEntry)
    added = true
  }
  if (!added) {
    return
  }
  base.drafts.set(candidateId, {
    ...(existing ?? incoming),
    fields: mergedFields,
  })
  base.warning = base.warning ?? CONFLICT_DECISION_REQUIRED_WARNING
  hub.persisted = base
}

function mergeEnvelopeConflictIntoHubPersisted(
  hub: SessionAutosaveHub,
  sessionId: string,
  candidateId: string,
  incoming: ConflictedEnvelopeAutosave,
): void {
  const base: PersistedSessionConflicts = hub.persisted ?? {
    sessionId,
    drafts: new Map<string, ConflictedDraftAutosave>(),
    envelopes: new Map<string, ConflictedEnvelopeAutosave>(),
    draftVersions: new Map<string, number | null>(),
    envelopeRevisions: new Map<string, number>(),
    warning: CONFLICT_DECISION_REQUIRED_WARNING,
  }
  const existing = base.envelopes.get(candidateId)
  const mergedFields = new Map(existing?.fields ?? [])
  let added = false
  for (const [fieldKey, entry] of incoming.fields.entries()) {
    const resolvedSeq = hub.resolvedFieldSeqs.get(resolvedFieldKey(candidateId, fieldKey)) ?? 0
    if (entry.editSeq <= resolvedSeq) {
      continue
    }
    const persistedPending = base.pendingEnvelopes?.get(candidateId)
    let matchingStalePatch: PendingEnvelopeFieldPatch | null = null
    if (persistedPending) {
      for (const patch of persistedPending.fieldPatches.values()) {
        if (
          patch.fieldKey === fieldKey
          && patch.editSeq !== undefined
          && patch.editSeq > entry.editSeq
          && patch.envelopeId === entry.patch.envelopeId
          && patch.expectedRevision <= entry.stagedExpectedRevision
        ) {
          if (!matchingStalePatch || (matchingStalePatch.editSeq ?? 0) < patch.editSeq) {
            matchingStalePatch = patch
          }
        }
      }
    }
    const effectiveEditSeq = Math.max(entry.editSeq, matchingStalePatch?.editSeq ?? 0)
    const prunePersistedPendingPatches = () => {
      if (!persistedPending) {
        return
      }
      for (const [path, patch] of Array.from(persistedPending.fieldPatches.entries())) {
        if (patch.fieldKey !== fieldKey) {
          continue
        }
        const sameStalePrecondition =
          patch.envelopeId === entry.patch.envelopeId
          && patch.expectedRevision <= entry.stagedExpectedRevision
        if (patch.editSeq === undefined || patch.editSeq <= entry.editSeq || sameStalePrecondition) {
          persistedPending.fieldPatches.delete(path)
        }
      }
      if (persistedPending.fieldPatches.size === 0) {
        base.pendingEnvelopes?.delete(candidateId)
      }
    }
    const prior = mergedFields.get(fieldKey)
    if (prior && prior.editSeq > effectiveEditSeq) {
      prunePersistedPendingPatches()
      if (entry.requiresConfirmation && !prior.requiresConfirmation) {
        mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
        added = true
      }
      continue
    }
    if (
      prior
      && prior.editSeq === effectiveEditSeq
      && !prior.needsRefresh
      && entry.needsRefresh
    ) {
      prunePersistedPendingPatches()
      mergedFields.set(fieldKey, {
        ...prior,
        requiresConfirmation: prior.requiresConfirmation || entry.requiresConfirmation,
      })
      added = true
      continue
    }
    let nextEntry: ConflictedEnvelopeFieldEntry = {
      ...entry,
      patch: { ...entry.patch },
      requiresConfirmation: Boolean(prior?.requiresConfirmation) || entry.requiresConfirmation,
      forcedRequiresConfirmation:
        Boolean(prior?.forcedRequiresConfirmation) || Boolean(entry.forcedRequiresConfirmation),
    }
    if (
      matchingStalePatch
      && matchingStalePatch.editSeq !== undefined
      && matchingStalePatch.editSeq > nextEntry.editSeq
    ) {
      // Preserve entry.originalBefore (authoritative baseline) when adopting newer value.
      nextEntry = {
        ...nextEntry,
        fieldPath: matchingStalePatch.fieldPath,
        patch: { ...matchingStalePatch, before: nextEntry.originalBefore },
        editSeq: matchingStalePatch.editSeq,
      }
    }
    prunePersistedPendingPatches()
    mergedFields.set(fieldKey, nextEntry)
    added = true
  }
  if (!added) {
    return
  }
  base.envelopes.set(candidateId, {
    ...(existing ?? incoming),
    fields: mergedFields,
  })
  base.warning = base.warning ?? CONFLICT_DECISION_REQUIRED_WARNING
  hub.persisted = base
}

function mergePendingDraftIntoHubPersisted(
  hub: SessionAutosaveHub,
  sessionId: string,
  candidateId: string,
  incoming: PendingDraftAutosave,
  warningMessage: string | null,
): void {
  const base: PersistedSessionConflicts = hub.persisted ?? {
    sessionId,
    drafts: new Map<string, ConflictedDraftAutosave>(),
    envelopes: new Map<string, ConflictedEnvelopeAutosave>(),
    pendingDrafts: new Map<string, PendingDraftAutosave>(),
    pendingEnvelopes: new Map<string, PendingEnvelopeAutosave>(),
    draftVersions: new Map<string, number | null>(),
    envelopeRevisions: new Map<string, number>(),
    warning: warningMessage,
  }
  const pendingDrafts = base.pendingDrafts ?? new Map<string, PendingDraftAutosave>()
  const existing = pendingDrafts.get(candidateId)
  const existingConflictFields = base.drafts.get(candidateId)?.fields
  const nextChanges = new Map(existing?.fieldChanges ?? [])
  const nextBefore = new Map(existing?.beforeValues ?? [])
  const nextSeqs = new Map(existing?.editSeqs ?? [])
  const nextFieldVersions = new Map<string, number | null>(existing?.fieldExpectedVersions ?? [])
  if (existing) {
    for (const fieldKey of existing.fieldChanges.keys()) {
      if (!nextFieldVersions.has(fieldKey)) {
        nextFieldVersions.set(fieldKey, existing.expectedVersion)
      }
    }
  }
  let added = false
  for (const [fieldKey, change] of incoming.fieldChanges.entries()) {
    const incomingSeq = incoming.editSeqs?.get(fieldKey) ?? 0
    const resolvedSeq = hub.resolvedFieldSeqs.get(resolvedFieldKey(candidateId, fieldKey)) ?? 0
    const conflictSeq = existingConflictFields?.get(fieldKey)?.editSeq ?? 0
    if (incomingSeq > 0 && incomingSeq <= Math.max(resolvedSeq, conflictSeq)) {
      continue
    }
    const existingSeq = nextSeqs.get(fieldKey)
    if (existingSeq !== undefined && incomingSeq > 0 && existingSeq > incomingSeq) {
      continue
    }
    nextChanges.set(fieldKey, { ...change })
    if (!nextBefore.has(fieldKey) && incoming.beforeValues.has(fieldKey)) {
      nextBefore.set(fieldKey, incoming.beforeValues.get(fieldKey))
    }
    if (!nextFieldVersions.has(fieldKey)) {
      nextFieldVersions.set(
        fieldKey,
        incoming.fieldExpectedVersions?.get(fieldKey) ?? incoming.expectedVersion,
      )
    }
    if (incomingSeq > 0) {
      nextSeqs.set(fieldKey, incomingSeq)
    }
    added = true
  }
  if (!added) {
    return
  }
  // Never upgrade a stale incoming edit to a newer sibling's expectedVersion:
  // keep the minimum expectedVersion on the container while preserving each
  // field's original expectedVersion in fieldExpectedVersions so newer cached
  // siblings are never reconciled against their own optimistic values.
  const mergedExpectedVersion =
    existing && existing.expectedVersion !== null && incoming.expectedVersion !== null
      ? Math.min(existing.expectedVersion, incoming.expectedVersion)
      : (existing?.expectedVersion ?? incoming.expectedVersion)
  pendingDrafts.set(candidateId, {
    ...(existing ?? incoming),
    expectedVersion: mergedExpectedVersion,
    fieldChanges: nextChanges,
    beforeValues: nextBefore,
    editSeqs: nextSeqs,
    fieldExpectedVersions: nextFieldVersions,
  })
  base.pendingDrafts = pendingDrafts
  base.warning = base.warning ?? warningMessage
  if (warningMessage) {
    base.pendingWarning = warningMessage
  }
  hub.persisted = base
}

function mergePendingEnvelopeIntoHubPersisted(
  hub: SessionAutosaveHub,
  sessionId: string,
  candidateId: string,
  incoming: PendingEnvelopeAutosave,
  warningMessage: string | null,
): void {
  const base: PersistedSessionConflicts = hub.persisted ?? {
    sessionId,
    drafts: new Map<string, ConflictedDraftAutosave>(),
    envelopes: new Map<string, ConflictedEnvelopeAutosave>(),
    pendingDrafts: new Map<string, PendingDraftAutosave>(),
    pendingEnvelopes: new Map<string, PendingEnvelopeAutosave>(),
    draftVersions: new Map<string, number | null>(),
    envelopeRevisions: new Map<string, number>(),
    warning: warningMessage,
  }
  const pendingEnvelopes = base.pendingEnvelopes ?? new Map<string, PendingEnvelopeAutosave>()
  const existing = pendingEnvelopes.get(candidateId)
  const existingConflictFields = base.envelopes.get(candidateId)?.fields
  const nextPatches = new Map(existing?.fieldPatches ?? [])
  let added = false
  for (const [path, patch] of incoming.fieldPatches.entries()) {
    const incomingSeq = patch.editSeq ?? 0
    const resolvedSeq = hub.resolvedFieldSeqs.get(resolvedFieldKey(candidateId, patch.fieldKey)) ?? 0
    const rejectedSeq =
      hub.rejectedPendingFieldSeqs.get(resolvedFieldKey(candidateId, patch.fieldKey)) ?? 0
    const conflictSeq = existingConflictFields?.get(patch.fieldKey)?.editSeq ?? 0
    if (incomingSeq > 0 && incomingSeq <= Math.max(resolvedSeq, rejectedSeq, conflictSeq)) {
      continue
    }
    const prior = nextPatches.get(path)
    if (prior?.editSeq !== undefined && incomingSeq > 0 && prior.editSeq > incomingSeq) {
      continue
    }
    nextPatches.set(path, { ...patch })
    added = true
  }
  if (!added) {
    return
  }
  // Never upgrade a stale incoming patch to a newer sibling's expectedRevision.
  const mergedExpectedRevision =
    existing && existing.envelopeId === incoming.envelopeId && existing.objectId === incoming.objectId
      ? Math.min(existing.expectedRevision, incoming.expectedRevision)
      : incoming.expectedRevision
  pendingEnvelopes.set(candidateId, {
    ...(existing ?? incoming),
    expectedRevision: mergedExpectedRevision,
    fieldPatches: nextPatches,
  })
  base.pendingEnvelopes = pendingEnvelopes
  base.warning = base.warning ?? warningMessage
  if (warningMessage) {
    base.pendingWarning = warningMessage
  }
  hub.persisted = base
}

function removeResolvedFieldFromHubPersisted(
  hub: SessionAutosaveHub,
  candidateId: string,
  fieldKey: string,
  persistenceKind: 'draft' | 'envelope',
  maxEditSeq: number,
): { removed: boolean; serverSnapshot: FieldRestoreSnapshot | null } {
  const persisted = hub.persisted
  if (!persisted) {
    return { removed: false, serverSnapshot: null }
  }
  let removed = false
  let serverSnapshot: FieldRestoreSnapshot | null = null
  if (persistenceKind === 'draft') {
    const conflict = persisted.drafts.get(candidateId)
    const entry = conflict?.fields.get(fieldKey)
    if (conflict && entry && entry.editSeq <= maxEditSeq) {
      if (!entry.needsRefresh) {
        serverSnapshot = {
          value: entry.serverValue,
          seedValue: entry.serverSeedValue,
          dirty: entry.serverDirty,
          staleValidation: entry.serverStaleValidation,
          version: entry.stagedExpectedVersion ?? conflict.expectedVersion,
        }
      }
      conflict.fields.delete(fieldKey)
      removed = true
      if (conflict.fields.size === 0) {
        persisted.drafts.delete(candidateId)
      }
    }
    const pending = persisted.pendingDrafts?.get(candidateId)
    if (pending && pending.fieldChanges.has(fieldKey)) {
      const pendingSeq = pending.editSeqs?.get(fieldKey)
      if (pendingSeq === undefined || pendingSeq <= maxEditSeq) {
        if (!serverSnapshot && pending.beforeValues.has(fieldKey)) {
          serverSnapshot = {
            value: pending.beforeValues.get(fieldKey) ?? null,
            dirty: false,
            staleValidation: false,
            version: pending.fieldExpectedVersions?.get(fieldKey) ?? pending.expectedVersion,
          }
        }
        pending.fieldChanges.delete(fieldKey)
        pending.beforeValues.delete(fieldKey)
        pending.editSeqs?.delete(fieldKey)
        pending.fieldExpectedVersions?.delete(fieldKey)
        removed = true
        if (pending.fieldChanges.size === 0) {
          persisted.pendingDrafts?.delete(candidateId)
        }
      }
    }
  } else {
    const conflict = persisted.envelopes.get(candidateId)
    const entry = conflict?.fields.get(fieldKey)
    if (conflict && entry && entry.editSeq <= maxEditSeq) {
      if (!entry.needsRefresh) {
        serverSnapshot = {
          value: entry.serverValue,
          seedValue: entry.serverSeedValue,
          dirty: entry.serverDirty,
          staleValidation: entry.serverStaleValidation,
          envelopeId: conflict.envelopeId,
          revision: entry.stagedExpectedRevision,
        }
      }
      conflict.fields.delete(fieldKey)
      removed = true
      if (conflict.fields.size === 0) {
        persisted.envelopes.delete(candidateId)
      }
    }
    const pending = persisted.pendingEnvelopes?.get(candidateId)
    if (pending) {
      for (const [path, patch] of Array.from(pending.fieldPatches.entries())) {
        if (
          patch.fieldKey === fieldKey
          && (patch.editSeq === undefined || patch.editSeq <= maxEditSeq)
        ) {
          if (!serverSnapshot) {
            serverSnapshot = {
              value: patch.before ?? null,
              dirty: false,
              staleValidation: false,
              envelopeId: patch.envelopeId,
              revision: patch.expectedRevision,
            }
          }
          pending.fieldPatches.delete(path)
          removed = true
        }
      }
      if (pending.fieldPatches.size === 0) {
        persisted.pendingEnvelopes?.delete(candidateId)
      }
    }
  }
  if (
    persisted.drafts.size === 0
    && persisted.envelopes.size === 0
    && (persisted.pendingDrafts?.size ?? 0) === 0
    && (persisted.pendingEnvelopes?.size ?? 0) === 0
  ) {
    hub.persisted = null
  } else if (
    persisted.drafts.size === 0
    && persisted.envelopes.size === 0
    && persisted.pendingWarning
  ) {
    persisted.warning = persisted.pendingWarning
  }
  return { removed, serverSnapshot }
}

function removeRejectedPendingEnvelopeFieldFromHubPersisted(
  hub: SessionAutosaveHub | null,
  candidateId: string,
  fieldKey: string,
  maxEditSeq?: number,
): void {
  const persisted = hub?.persisted
  const pending = persisted?.pendingEnvelopes?.get(candidateId)
  if (!persisted || !pending) {
    return
  }
  for (const [path, patch] of Array.from(pending.fieldPatches.entries())) {
    if (
      patch.fieldKey === fieldKey
      && (maxEditSeq === undefined || patch.editSeq === undefined || patch.editSeq <= maxEditSeq)
    ) {
      pending.fieldPatches.delete(path)
    }
  }
  if (pending.fieldPatches.size === 0) {
    persisted.pendingEnvelopes?.delete(candidateId)
  }
  if (
    persisted.drafts.size === 0
    && persisted.envelopes.size === 0
    && (persisted.pendingDrafts?.size ?? 0) === 0
    && (persisted.pendingEnvelopes?.size ?? 0) === 0
  ) {
    hub.persisted = null
  }
}

function cloneConflictedDraftsMap(
  source: Map<string, ConflictedDraftAutosave>,
): Map<string, ConflictedDraftAutosave> {
  const copy = new Map<string, ConflictedDraftAutosave>()
  for (const [candidateId, conflict] of source.entries()) {
    if (conflict.fields.size === 0) {
      continue
    }
    const fields = new Map<string, ConflictedDraftFieldEntry>()
    for (const [fieldKey, entry] of conflict.fields.entries()) {
      fields.set(fieldKey, { ...entry, change: { ...entry.change } })
    }
    copy.set(candidateId, { ...conflict, fields })
  }
  return copy
}

function cloneConflictedEnvelopesMap(
  source: Map<string, ConflictedEnvelopeAutosave>,
): Map<string, ConflictedEnvelopeAutosave> {
  const copy = new Map<string, ConflictedEnvelopeAutosave>()
  for (const [candidateId, conflict] of source.entries()) {
    if (conflict.fields.size === 0) {
      continue
    }
    const fields = new Map<string, ConflictedEnvelopeFieldEntry>()
    for (const [fieldKey, entry] of conflict.fields.entries()) {
      fields.set(fieldKey, { ...entry, patch: { ...entry.patch } })
    }
    copy.set(candidateId, { ...conflict, fields })
  }
  return copy
}

export interface UseAutosaveReturn {
  debounceMs: number
  dirtyFieldKeys: string[]
  isDirty: boolean
  hasPendingEdits: boolean
  hasConflicts: boolean
  fieldConflicts: AutosaveFieldConflict[]
  isSaving: boolean
  warning: string | null
  queueFieldChange: (fieldChange: CurationDraftFieldChange) => void
  queueFieldChanges: (fieldChanges: CurationDraftFieldChange[]) => void
  flush: () => Promise<boolean>
  refreshFieldConflict: (
    candidateId: string,
    fieldKey: string,
    override?: CurationDraftFieldChange,
  ) => Promise<boolean>
  confirmFieldConflict: (
    candidateId: string,
    fieldKey: string,
    override?: CurationDraftFieldChange,
  ) => Promise<boolean>
  discardFieldConflict: (candidateId: string, fieldKey: string) => Promise<boolean>
  getFieldConflict: (candidateId: string, fieldKey: string) => AutosaveFieldConflict | null
  hasConflictsNow: () => boolean
  isFieldPendingOrConflicted: (candidateId: string, fieldKey: string) => boolean
  wasFieldRejected: (candidateId: string, fieldKey: string) => boolean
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
  beforeValues?: Map<string, unknown>,
  editSeqs?: Map<string, number>,
  fieldExpectedVersions?: Map<string, number | null>,
): PendingDraftAutosave {
  const nextFieldChanges = new Map(pendingDraft.fieldChanges)
  const nextBeforeValues = new Map(pendingDraft.beforeValues)
  const nextEditSeqs = new Map(pendingDraft.editSeqs ?? [])
  const nextFieldExpectedVersions = new Map<string, number | null>(
    pendingDraft.fieldExpectedVersions ?? [],
  )
  for (const fieldKey of pendingDraft.fieldChanges.keys()) {
    if (!nextFieldExpectedVersions.has(fieldKey)) {
      nextFieldExpectedVersions.set(fieldKey, pendingDraft.expectedVersion)
    }
  }
  for (const fieldChange of fieldChanges) {
    const existingSeq = nextEditSeqs.get(fieldChange.field_key)
    const incomingSeq = editSeqs?.get(fieldChange.field_key)
    if (
      nextFieldChanges.has(fieldChange.field_key)
      && existingSeq !== undefined
      && incomingSeq !== undefined
      && existingSeq > incomingSeq
    ) {
      continue
    }
    nextFieldChanges.set(fieldChange.field_key, fieldChange)
    if (!nextBeforeValues.has(fieldChange.field_key) && beforeValues?.has(fieldChange.field_key)) {
      nextBeforeValues.set(fieldChange.field_key, beforeValues.get(fieldChange.field_key))
    }
    if (!nextFieldExpectedVersions.has(fieldChange.field_key)) {
      nextFieldExpectedVersions.set(
        fieldChange.field_key,
        fieldExpectedVersions?.get(fieldChange.field_key) ?? pendingDraft.expectedVersion,
      )
    }
    if (incomingSeq !== undefined) {
      nextEditSeqs.set(
        fieldChange.field_key,
        Math.max(nextEditSeqs.get(fieldChange.field_key) ?? 0, incomingSeq),
      )
    }
  }

  return {
    ...pendingDraft,
    fieldChanges: nextFieldChanges,
    beforeValues: nextBeforeValues,
    editSeqs: nextEditSeqs,
    fieldExpectedVersions: nextFieldExpectedVersions,
  }
}

function upsertPendingDraft(
  pendingDrafts: Map<string, PendingDraftAutosave>,
  pendingDraft: PendingDraftAutosave,
): void {
  if (pendingDraft.fieldChanges.size === 0) {
    pendingDrafts.delete(pendingDraft.candidateId)
    return
  }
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

function resolveChangeLocalValue(
  change: CurationDraftFieldChange,
  seedValue: unknown,
): unknown {
  return change.revert_to_seed ? seedValue ?? null : change.value ?? null
}

function mergePendingEnvelopePatches(
  pendingEnvelope: PendingEnvelopeAutosave,
  fieldPatches: PendingEnvelopeFieldPatch[],
): PendingEnvelopeAutosave {
  const nextFieldPatches = new Map(pendingEnvelope.fieldPatches)

  for (const fieldPatch of fieldPatches) {
    const existingPatch = nextFieldPatches.get(fieldPatch.fieldPath)
    if (
      existingPatch
      && existingPatch.editSeq !== undefined
      && fieldPatch.editSeq !== undefined
      && existingPatch.editSeq > fieldPatch.editSeq
    ) {
      continue
    }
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
  if (pendingEnvelope.fieldPatches.size === 0) {
    pendingEnvelopes.delete(pendingEnvelope.candidateId)
    return
  }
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

function buildFieldConflictsSnapshot(
  conflictedDrafts: Map<string, ConflictedDraftAutosave>,
  conflictedEnvelopes: Map<string, ConflictedEnvelopeAutosave>,
): AutosaveFieldConflict[] {
  const conflicts: AutosaveFieldConflict[] = []
  for (const draftConflict of conflictedDrafts.values()) {
    for (const entry of draftConflict.fields.values()) {
      conflicts.push({
        candidateId: draftConflict.candidateId,
        fieldKey: entry.fieldKey,
        fieldPath: null,
        persistenceKind: 'draft',
        localValue: resolveChangeLocalValue(entry.change, entry.serverSeedValue),
        serverValue: entry.serverValue,
        needsRefresh: entry.needsRefresh,
      })
    }
  }
  for (const envelopeConflict of conflictedEnvelopes.values()) {
    for (const entry of envelopeConflict.fields.values()) {
      conflicts.push({
        candidateId: envelopeConflict.candidateId,
        fieldKey: entry.fieldKey,
        fieldPath: entry.fieldPath,
        persistenceKind: 'envelope',
        localValue: entry.patch.value ?? null,
        serverValue: entry.serverValue,
        needsRefresh: entry.needsRefresh,
      })
    }
  }
  return conflicts
}

export function useAutosave(
  options: UseAutosaveOptions = {},
): UseAutosaveReturn {
  const debounceMs = options.debounceMs ?? DEFAULT_AUTOSAVE_DEBOUNCE_MS
  const queryClient = useQueryClient()
  const { activeCandidate, activeCandidateId, session, setWorkspace, workspace } =
    useCurationWorkspaceContext()

  const mountIdRef = useRef<number>(allocateMountId())

  const initialPersisted = useMemo(() => {
    return readPersistedConflicts(queryClient, session.session_id)
    // Read only on initial mount; session switches are handled explicitly below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const initialPendingDrafts = useMemo(() => {
    if (!initialPersisted?.pendingDrafts) {
      return new Map<string, PendingDraftAutosave>()
    }
    const filtered = new Map<string, PendingDraftAutosave>()
    for (const [cid, pending] of initialPersisted.pendingDrafts.entries()) {
      const changes = new Map<string, CurationDraftFieldChange>()
      const before = new Map<string, unknown>()
      const seqs = new Map<string, number>()
      const fieldVersions = new Map<string, number | null>()
      const conflictFields = initialPersisted.drafts.get(cid)?.fields
      for (const [fkey, change] of pending.fieldChanges.entries()) {
        const seq = pending.editSeqs?.get(fkey) ?? 0
        const conflictSeq = conflictFields?.get(fkey)?.editSeq ?? 0
        if (
          seq > 0
          && seq <= Math.max(getResolvedFieldSeq(queryClient, pending.sessionId, cid, fkey), conflictSeq)
        ) {
          continue
        }
        changes.set(fkey, { ...change })
        if (pending.beforeValues.has(fkey)) {
          before.set(fkey, pending.beforeValues.get(fkey))
        }
        if (seq > 0) {
          seqs.set(fkey, seq)
        }
        fieldVersions.set(fkey, pending.fieldExpectedVersions?.get(fkey) ?? pending.expectedVersion)
      }
      if (changes.size > 0) {
        filtered.set(cid, {
          ...pending,
          fieldChanges: changes,
          beforeValues: before,
          editSeqs: seqs,
          fieldExpectedVersions: fieldVersions,
        })
      }
    }
    return filtered
    // Read only on initial mount; session switches are handled explicitly below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const initialPendingEnvelopes = useMemo(() => {
    if (!initialPersisted?.pendingEnvelopes) {
      return new Map<string, PendingEnvelopeAutosave>()
    }
    const filtered = new Map<string, PendingEnvelopeAutosave>()
    for (const [cid, pending] of initialPersisted.pendingEnvelopes.entries()) {
      const patches = new Map<string, PendingEnvelopeFieldPatch>()
      const conflictFields = initialPersisted.envelopes.get(cid)?.fields
      for (const [path, patch] of pending.fieldPatches.entries()) {
        const seq = patch.editSeq ?? 0
        const conflictSeq = conflictFields?.get(patch.fieldKey)?.editSeq ?? 0
        if (
          seq > 0
          && seq
            <= Math.max(
              getResolvedFieldSeq(queryClient, pending.sessionId, cid, patch.fieldKey),
              getRejectedPendingFieldSeq(queryClient, pending.sessionId, cid, patch.fieldKey),
              conflictSeq,
            )
        ) {
          continue
        }
        patches.set(path, { ...patch })
      }
      if (patches.size > 0) {
        filtered.set(cid, { ...pending, fieldPatches: patches })
      }
    }
    return filtered
    // Read only on initial mount; session switches are handled explicitly below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const [isSaving, setIsSaving] = useState(false)
  const [hasHubInFlight, setHasHubInFlight] = useState(() =>
    hasPredecessorHubInFlight(queryClient, session.session_id, mountIdRef.current),
  )
  const [hasQueuedEdits, setHasQueuedEdits] = useState(
    () => initialPendingDrafts.size > 0 || initialPendingEnvelopes.size > 0,
  )
  const [fieldConflicts, setFieldConflicts] = useState<AutosaveFieldConflict[]>(() =>
    initialPersisted
      ? buildFieldConflictsSnapshot(initialPersisted.drafts, initialPersisted.envelopes)
      : [],
  )
  const [warning, setWarning] = useState<string | null>(() => initialPersisted?.warning ?? null)
  const warningRef = useRef<string | null>(initialPersisted?.warning ?? null)
  const nonConflictWarningRef = useRef<string | null>(
    initialPersisted?.pendingWarning
    ?? (
      initialPersisted?.warning && !CONFLICT_ONLY_WARNINGS.has(initialPersisted.warning)
        ? initialPersisted.warning
        : null
    ),
  )
  const setWarningTracked = useCallback((nextWarning: string | null) => {
    warningRef.current = nextWarning
    if (nextWarning && !CONFLICT_ONLY_WARNINGS.has(nextWarning)) {
      nonConflictWarningRef.current = nextWarning
    }
    setWarning(nextWarning)
  }, [])
  const timerRef = useRef<number | null>(null)
  const scheduledCandidateIdRef = useRef<string | null>(null)
  const activeSessionIdRef = useRef<string>(session.session_id)
  const latestWorkspaceRef = useRef<CurationWorkspace>(workspace)
  const selfWrittenWorkspacesRef = useRef<WeakSet<CurationWorkspace>>(new WeakSet())
  const lastSelfWrittenWorkspaceRef = useRef<CurationWorkspace | null>(null)
  const pendingDraftsRef = useRef<Map<string, PendingDraftAutosave>>(initialPendingDrafts)
  const inFlightDraftsRef = useRef<Map<string, PendingDraftAutosave>>(new Map())
  const conflictedDraftsRef = useRef<Map<string, ConflictedDraftAutosave>>(
    initialPersisted ? cloneConflictedDraftsMap(initialPersisted.drafts) : new Map(),
  )
  const pendingEnvelopesRef = useRef<Map<string, PendingEnvelopeAutosave>>(initialPendingEnvelopes)
  const inFlightEnvelopesRef = useRef<Map<string, PendingEnvelopeAutosave>>(new Map())
  const conflictedEnvelopesRef = useRef<Map<string, ConflictedEnvelopeAutosave>>(
    initialPersisted ? cloneConflictedEnvelopesMap(initialPersisted.envelopes) : new Map(),
  )
  const rejectedFieldsRef = useRef<Map<string, Set<string>>>(new Map())
  const draftVersionsRef = useRef<Map<string, number | null>>(
    initialPersisted
      ? new Map(initialPersisted.draftVersions)
      : new Map(
          workspace.candidates.map((candidate) => [candidate.candidate_id, candidate.draft.version]),
        ),
  )
  const envelopeRevisionsRef = useRef<Map<string, number>>(
    (() => {
      if (initialPersisted) {
        return new Map(initialPersisted.envelopeRevisions)
      }
      const initial = new Map<string, number>()
      for (const candidate of workspace.candidates) {
        const ref = candidate.projection_ref
        if (ref) {
          initial.set(
            ref.envelope_id,
            Math.max(ref.envelope_revision, initial.get(ref.envelope_id) ?? 0),
          )
        }
      }
      return initial
    })(),
  )
  const previousActiveCandidateIdRef = useRef<string | null>(activeCandidateId)
  const mountedRef = useRef(true)
  const saveSequenceRef = useRef<Promise<boolean> | null>(null)
  const localInFlightOpsRef = useRef<
    Set<{ promise: Promise<boolean>; fields?: HubTrackedField[] }>
  >(new Set())
  const localResolvedFieldSeqsRef = useRef<Map<string, number>>(new Map())
  const scheduleAutosaveRef = useRef<((candidateId: string) => void) | null>(null)
  const pendingAutoScheduleCandidateIdsRef = useRef<string[]>([])
  const autoDebounceAttemptedRef = useRef<Set<string>>(new Set())

  const requestAutosaveSchedule = useCallback((candidateId: string) => {
    if (scheduleAutosaveRef.current) {
      scheduleAutosaveRef.current(candidateId)
    } else if (!pendingAutoScheduleCandidateIdsRef.current.includes(candidateId)) {
      pendingAutoScheduleCandidateIdsRef.current.push(candidateId)
    }
  }, [])

  const hasAnyConflicts = useCallback(
    () =>
      Array.from(conflictedDraftsRef.current.values()).some((item) => item.fields.size > 0)
      || Array.from(conflictedEnvelopesRef.current.values()).some((item) => item.fields.size > 0),
    [],
  )

  const hasAnyPending = useCallback(
    () =>
      Array.from(pendingDraftsRef.current.values()).some((item) => item.fieldChanges.size > 0)
      || Array.from(pendingEnvelopesRef.current.values()).some((item) => item.fieldPatches.size > 0),
    [],
  )

  const hasAnyRejectedFields = useCallback(
    () => Array.from(rejectedFieldsRef.current.values()).some((set) => set.size > 0),
    [],
  )

  const syncWarningAfterResolution = useCallback(() => {
    if (hasAnyConflicts()) {
      setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
    } else if (hasAnyRejectedFields() || hasAnyPending()) {
      const preserved =
        (warningRef.current && !CONFLICT_ONLY_WARNINGS.has(warningRef.current)
          ? warningRef.current
          : null)
        ?? nonConflictWarningRef.current
      setWarningTracked(preserved)
    } else {
      nonConflictWarningRef.current = null
      setWarningTracked(null)
    }
  }, [hasAnyConflicts, hasAnyPending, hasAnyRejectedFields, setWarningTracked])

  const persistConflictsForWorkspace = useCallback(
    (targetWorkspace: CurationWorkspace) => {
      if (
        isResetMount(queryClient, mountIdRef.current)
        || targetWorkspace.session.session_id !== activeSessionIdRef.current
      ) {
        return
      }
      if (!mountedRef.current) {
        if (isSupersededSessionOwner(queryClient, activeSessionIdRef.current, mountIdRef.current)) {
          return
        }
        const persistPending = hasAnyPending()
        const hasLocalStateToPersist = hasAnyConflicts() || persistPending
        const hub = hasLocalStateToPersist
          ? getOrCreateSessionHub(queryClient, activeSessionIdRef.current)
          : getSessionHub(queryClient, activeSessionIdRef.current)
        if (!hub) {
          return
        }
        // While unmounted, hub.activeListener is null so a superseded predecessor
        // may also have merged conflicts or pending edits into hub.persisted.
        // Merge our state into hub.persisted instead of clobbering it wholesale.
        for (const [cid, draftConflict] of conflictedDraftsRef.current.entries()) {
          if (draftConflict.fields.size > 0) {
            mergeDraftConflictIntoHubPersisted(hub, activeSessionIdRef.current, cid, draftConflict)
          }
        }
        for (const [cid, envelopeConflict] of conflictedEnvelopesRef.current.entries()) {
          if (envelopeConflict.fields.size > 0) {
            mergeEnvelopeConflictIntoHubPersisted(
              hub,
              activeSessionIdRef.current,
              cid,
              envelopeConflict,
            )
          }
        }
        if (persistPending) {
          for (const [cid, pendingDraft] of pendingDraftsRef.current.entries()) {
            if (pendingDraft.fieldChanges.size > 0) {
              mergePendingDraftIntoHubPersisted(
                hub,
                activeSessionIdRef.current,
                cid,
                pendingDraft,
                warningRef.current,
              )
            }
          }
          for (const [cid, pendingEnvelope] of pendingEnvelopesRef.current.entries()) {
            if (pendingEnvelope.fieldPatches.size > 0) {
              mergePendingEnvelopeIntoHubPersisted(
                hub,
                activeSessionIdRef.current,
                cid,
                pendingEnvelope,
                warningRef.current,
              )
            }
          }
        }
        if (hub.persisted) {
          // Prune any persisted entries superseded by resolvedFieldSeqs.
          for (const [cid, conflict] of Array.from(hub.persisted.drafts.entries())) {
            for (const [fkey, entry] of Array.from(conflict.fields.entries())) {
              if (entry.editSeq <= (hub.resolvedFieldSeqs.get(resolvedFieldKey(cid, fkey)) ?? 0)) {
                conflict.fields.delete(fkey)
              }
            }
            if (conflict.fields.size === 0) {
              hub.persisted.drafts.delete(cid)
            }
          }
          for (const [cid, conflict] of Array.from(hub.persisted.envelopes.entries())) {
            for (const [fkey, entry] of Array.from(conflict.fields.entries())) {
              if (entry.editSeq <= (hub.resolvedFieldSeqs.get(resolvedFieldKey(cid, fkey)) ?? 0)) {
                conflict.fields.delete(fkey)
              }
            }
            if (conflict.fields.size === 0) {
              hub.persisted.envelopes.delete(cid)
            }
          }
          if (hub.persisted.pendingDrafts) {
            for (const [cid, pending] of Array.from(hub.persisted.pendingDrafts.entries())) {
              for (const fkey of Array.from(pending.fieldChanges.keys())) {
                const seq = pending.editSeqs?.get(fkey) ?? 0
                if (seq > 0 && seq <= (hub.resolvedFieldSeqs.get(resolvedFieldKey(cid, fkey)) ?? 0)) {
                  pending.fieldChanges.delete(fkey)
                  pending.beforeValues.delete(fkey)
                  pending.editSeqs?.delete(fkey)
                  pending.fieldExpectedVersions?.delete(fkey)
                }
              }
              if (pending.fieldChanges.size === 0) {
                hub.persisted.pendingDrafts.delete(cid)
              }
            }
          }
          if (hub.persisted.pendingEnvelopes) {
            for (const [cid, pending] of Array.from(hub.persisted.pendingEnvelopes.entries())) {
              for (const [path, patch] of Array.from(pending.fieldPatches.entries())) {
                const seq = patch.editSeq ?? 0
                if (
                  seq > 0
                  && seq <= (hub.resolvedFieldSeqs.get(resolvedFieldKey(cid, patch.fieldKey)) ?? 0)
                ) {
                  pending.fieldPatches.delete(path)
                }
              }
              if (pending.fieldPatches.size === 0) {
                hub.persisted.pendingEnvelopes.delete(cid)
              }
            }
          }
          for (const [cid, ver] of draftVersionsRef.current.entries()) {
            const prev = hub.persisted.draftVersions.get(cid) ?? null
            hub.persisted.draftVersions.set(
              cid,
              prev !== null && ver !== null ? Math.max(prev, ver) : (ver ?? prev),
            )
          }
          for (const [eid, rev] of envelopeRevisionsRef.current.entries()) {
            hub.persisted.envelopeRevisions.set(
              eid,
              Math.max(hub.persisted.envelopeRevisions.get(eid) ?? 0, rev),
            )
          }
          if (warningRef.current !== null) {
            hub.persisted.warning = warningRef.current
          }
          if (nonConflictWarningRef.current !== null) {
            hub.persisted.pendingWarning = nonConflictWarningRef.current
          }
          if (
            hub.persisted.drafts.size === 0
            && hub.persisted.envelopes.size === 0
            && (hub.persisted.pendingDrafts?.size ?? 0) === 0
            && (hub.persisted.pendingEnvelopes?.size ?? 0) === 0
          ) {
            hub.persisted = null
          }
        }
        return
      }
      if (!hasAnyConflicts()) {
        writePersistedConflicts(
          queryClient,
          activeSessionIdRef.current,
          null,
          mountIdRef.current,
        )
        return
      }
      writePersistedConflicts(
        queryClient,
        activeSessionIdRef.current,
        {
          sessionId: activeSessionIdRef.current,
          drafts: cloneConflictedDraftsMap(conflictedDraftsRef.current),
          envelopes: cloneConflictedEnvelopesMap(conflictedEnvelopesRef.current),
          draftVersions: new Map(draftVersionsRef.current),
          envelopeRevisions: new Map(envelopeRevisionsRef.current),
          warning: warningRef.current,
          ...(nonConflictWarningRef.current !== null
            ? { pendingWarning: nonConflictWarningRef.current }
            : {}),
        },
        mountIdRef.current,
      )
    },
    [hasAnyConflicts, hasAnyPending, queryClient],
  )

  const commitWorkspace = useCallback(
    (
      nextWorkspace:
        | CurationWorkspace
        | ((currentWorkspace: CurationWorkspace) => CurationWorkspace),
    ) => {
      if (isResetMount(queryClient, mountIdRef.current)) {
        return
      }
      let committedResolved: CurationWorkspace | null = null
      setWorkspace((currentWorkspace) => {
        const resolved =
          typeof nextWorkspace === 'function'
            ? nextWorkspace(currentWorkspace)
            : nextWorkspace
        committedResolved = resolved
        selfWrittenWorkspacesRef.current.add(resolved)
        lastSelfWrittenWorkspaceRef.current = resolved
        latestWorkspaceRef.current = resolved
        const optimisticFields = getOrCreateSessionHub(
          queryClient,
          resolved.session.session_id,
        ).optimisticFields
        for (const candidate of resolved.candidates) {
          const cid = candidate.candidate_id
          const unsavedKeys = new Set<string>()
          const pd = pendingDraftsRef.current.get(cid)
          if (pd) {
            for (const fk of pd.fieldChanges.keys()) unsavedKeys.add(fk)
          }
          const cd = conflictedDraftsRef.current.get(cid)
          if (cd) {
            for (const fk of cd.fields.keys()) unsavedKeys.add(fk)
          }
          const pe = pendingEnvelopesRef.current.get(cid)
          if (pe) {
            for (const patch of pe.fieldPatches.values()) unsavedKeys.add(patch.fieldKey)
          }
          const ce = conflictedEnvelopesRef.current.get(cid)
          if (ce) {
            for (const fk of ce.fields.keys()) unsavedKeys.add(fk)
          }
          for (const field of candidate.draft.fields) {
            const key = resolvedFieldKey(cid, field.field_key)
            if (unsavedKeys.has(field.field_key)) {
              optimisticFields.set(key, {
                version: candidate.draft.version ?? null,
                envelopeId: candidate.projection_ref?.envelope_id ?? null,
                revision: candidate.projection_ref?.envelope_revision ?? null,
                value: field.value ?? null,
                dirty: field.dirty,
                staleValidation: field.stale_validation,
              })
            } else {
              optimisticFields.delete(key)
            }
          }
        }
        persistConflictsForWorkspace(resolved)
        return resolved
      })
      // React Query's setQueryData runs structural sharing synchronously and stores a
      // structurally-shared object reference that differs from `resolved`. Record that
      // exact cached reference too so our workspace effect never reconciles our own
      // optimistic commit as an external authoritative server update.
      if (committedResolved !== null) {
        const cachedAfterCommit = getCachedWorkspace(queryClient, activeSessionIdRef.current)
        if (cachedAfterCommit && isSameWorkspaceSnapshot(committedResolved, cachedAfterCommit)) {
          selfWrittenWorkspacesRef.current.add(cachedAfterCommit)
          lastSelfWrittenWorkspaceRef.current = cachedAfterCommit
          latestWorkspaceRef.current = cachedAfterCommit
        }
      }
    },
    [persistConflictsForWorkspace, queryClient, setWorkspace],
  )

  const markFieldRejected = useCallback((candidateId: string, fieldKey: string) => {
    const existing = rejectedFieldsRef.current.get(candidateId) ?? new Set<string>()
    existing.add(fieldKey)
    rejectedFieldsRef.current.set(candidateId, existing)
  }, [])

  const clearFieldRejected = useCallback((candidateId: string, fieldKey: string) => {
    const existing = rejectedFieldsRef.current.get(candidateId)
    if (!existing) {
      return
    }
    existing.delete(fieldKey)
    if (existing.size === 0) {
      rejectedFieldsRef.current.delete(candidateId)
    }
  }, [])

  const syncQueueAndConflictState = useCallback(() => {
    persistConflictsForWorkspace(latestWorkspaceRef.current)
    if (!mountedRef.current) {
      return
    }
    setHasQueuedEdits(hasAnyPending())
    setFieldConflicts(
      buildFieldConflictsSnapshot(conflictedDraftsRef.current, conflictedEnvelopesRef.current),
    )
  }, [hasAnyPending, persistConflictsForWorkspace])

  const markLocalFieldResolved = useCallback((candidateId: string, fieldKey: string, editSeq: number) => {
    const key = resolvedFieldKey(candidateId, fieldKey)
    localResolvedFieldSeqsRef.current.set(
      key,
      Math.max(localResolvedFieldSeqsRef.current.get(key) ?? 0, editSeq),
    )
  }, [])

  const trackSave = useCallback((
    result: Promise<boolean>,
    fields?: HubTrackedField[],
  ) => {
    const pending = result.catch(() => false)
    saveSequenceRef.current = pending
    const localOp = { promise: pending, fields }
    localInFlightOpsRef.current.add(localOp)
    const sessionId = activeSessionIdRef.current
    const mountId = mountIdRef.current
    if (isResetMount(queryClient, mountId)) {
      return
    }
    const hub = getOrCreateSessionHub(queryClient, sessionId)
    const op: HubInFlightOperation = { mountId, promise: pending, fields }
    const tracked = pending.then((succeeded) => {
      localInFlightOpsRef.current.delete(localOp)
      if (isResetMount(queryClient, mountId)) {
        return succeeded
      }
      hub.inFlightOperations.delete(op)
      if (hub.activeListener && hub.activeListener.mountId !== mountId) {
        hub.activeListener.onHubInFlightChanged()
      }
      if (saveSequenceRef.current === pending) {
        saveSequenceRef.current = null
        syncQueueAndConflictState()
      }
      evictSessionHubIfSettled(queryClient, sessionId)
      return succeeded
    })
    localOp.promise = tracked
    op.promise = tracked
    hub.inFlightOperations.add(op)
    if (hub.activeListener && hub.activeListener.mountId !== mountId) {
      hub.activeListener.onHubInFlightChanged()
    }
  }, [queryClient, syncQueueAndConflictState])

  const inProgressRequestRef = useRef<Promise<boolean> | null>(null)
  const pauseInFlightRef = useRef(false)
  const sessionStatusRef = useRef(session.status)
  const flushAllPendingChangesRef = useRef<
    ((options?: FlushOptions) => Promise<boolean>) | null
  >(null)
  const pauseSessionRef = useRef<((options?: FlushOptions) => Promise<boolean>) | null>(null)

  const reapplyUnsavedChangesToWorkspace = useCallback(
    (
      baseWorkspace: CurationWorkspace,
      extraChangesByCandidate?: Map<string, CurationDraftFieldChange[]>,
    ): CurationWorkspace => {
      let nextWorkspace = baseWorkspace
      const allCandidateIds = new Set<string>([
        ...pendingDraftsRef.current.keys(),
        ...conflictedDraftsRef.current.keys(),
        ...pendingEnvelopesRef.current.keys(),
        ...conflictedEnvelopesRef.current.keys(),
        ...(extraChangesByCandidate?.keys() ?? []),
      ])

      for (const candidateId of allCandidateIds) {
        const changes: CurationDraftFieldChange[] = []
        const extra = extraChangesByCandidate?.get(candidateId)
        if (extra) {
          changes.push(...extra)
        }
        const pendingDraft = pendingDraftsRef.current.get(candidateId)
        if (pendingDraft) {
          changes.push(...pendingDraft.fieldChanges.values())
        }
        const conflictedDraft = conflictedDraftsRef.current.get(candidateId)
        if (conflictedDraft) {
          for (const entry of conflictedDraft.fields.values()) {
            changes.push(entry.change)
          }
        }
        const pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        if (pendingEnvelope) {
          changes.push(
            ...envelopePatchesToDraftFieldChanges(Array.from(pendingEnvelope.fieldPatches.values())),
          )
        }
        const conflictedEnvelope = conflictedEnvelopesRef.current.get(candidateId)
        if (conflictedEnvelope) {
          changes.push(
            ...envelopePatchesToDraftFieldChanges(
              Array.from(conflictedEnvelope.fields.values()).map((entry) => entry.patch),
            ),
          )
        }
        if (changes.length > 0) {
          nextWorkspace = applyDraftFieldChangesToWorkspace(nextWorkspace, candidateId, changes)
        }
      }

      return nextWorkspace
    },
    [],
  )

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current)
      timerRef.current = null
      scheduledCandidateIdRef.current = null
    }
  }, [])

  const reconcileAuthoritativeWorkspace = useCallback(
    (
      authoritativeWorkspace: CurationWorkspace,
      options: { fromAuthoritativeFetch: boolean; candidateIds?: Set<string> },
    ): {
      conflictsMutated: boolean
      pendingMutated: boolean
      promotedToDecision: boolean
      recoveredCandidateIds: string[]
    } => {
      if (
        isResetMount(queryClient, mountIdRef.current)
        || authoritativeWorkspace.session.session_id !== activeSessionIdRef.current
      ) {
        return {
          conflictsMutated: false,
          pendingMutated: false,
          promotedToDecision: false,
          recoveredCandidateIds: [],
        }
      }
      const optimisticFields = getSessionHub(
        queryClient,
        authoritativeWorkspace.session.session_id,
      )?.optimisticFields
      if (options.fromAuthoritativeFetch && optimisticFields) {
        for (const candidate of authoritativeWorkspace.candidates) {
          if (!options.candidateIds || options.candidateIds.has(candidate.candidate_id)) {
            for (const field of candidate.draft.fields) {
              optimisticFields.delete(resolvedFieldKey(candidate.candidate_id, field.field_key))
            }
          }
        }
      }

      const candidatesById = new Map(
        authoritativeWorkspace.candidates.map((candidate) => [candidate.candidate_id, candidate]),
      )

      let conflictsMutated = false
      let pendingMutated = false
      let promotedToDecision = false

      // Collect non-overlapping conflict recoveries here so pre-existing pending
      // queues (Sections 2 & 4) are ALWAYS reconciled at their original
      // preconditions BEFORE recovered fields are merged in.
      const recoveredDraftsByCandidate = new Map<
        string,
        {
          sessionId: string
          draftId: string
          version: number | null
          changes: CurationDraftFieldChange[]
          beforeValues: Map<string, unknown>
          editSeqs: Map<string, number>
        }
      >()
      const recoveredEnvelopesByCandidate = new Map<
        string,
        {
          sessionId: string
          envelopeId: string
          objectId: string
          revision: number
          patches: PendingEnvelopeFieldPatch[]
        }
      >()

      // 1) Reconcile ALL draft conflicts against the untouched authoritative snapshot.
      for (const [candidateId, draftConflict] of Array.from(conflictedDraftsRef.current.entries())) {
        if (options.candidateIds && !options.candidateIds.has(candidateId)) {
          continue
        }
        const candidate = candidatesById.get(candidateId)
        if (!candidate || draftConflict.fields.size === 0) {
          continue
        }
        // Never regress a conflict to an older stale snapshot (e.g. cached v1
        // workspace after a background refresh already reconciled v2).
        if (
          draftConflict.expectedVersion !== null
          && candidate.draft.version !== null
          && candidate.draft.version < draftConflict.expectedVersion
        ) {
          continue
        }
        const candidateVersionChanged =
          candidate.draft.version !== draftConflict.expectedVersion
        const hasNeedsRefresh = Array.from(draftConflict.fields.values()).some(
          (entry) => entry.needsRefresh,
        )
        if (!candidateVersionChanged && !(options.fromAuthoritativeFetch && hasNeedsRefresh)) {
          continue
        }

        const nextFields = new Map<string, ConflictedDraftFieldEntry>()
        const nonOverlappingChanges: CurationDraftFieldChange[] = []
        const nonOverlappingBefore = new Map<string, unknown>()
        const nonOverlappingEditSeqs = new Map<string, number>()
        let allConflictFieldsReconciled = true

        for (const entry of draftConflict.fields.values()) {
          if (
            entry.editSeq
            <= getResolvedFieldSeq(queryClient, draftConflict.sessionId, candidateId, entry.fieldKey)
          ) {
            conflictsMutated = true
            continue
          }
          const authoritativeField = findCandidateField(candidate, entry.fieldKey)
          if (
            !options.fromAuthoritativeFetch
            && isFieldOptimisticOverlay(optimisticFields, candidate, entry.fieldKey, authoritativeField)
          ) {
            nextFields.set(entry.fieldKey, entry)
            allConflictFieldsReconciled = false
            continue
          }
          const serverValue = authoritativeField
            ? authoritativeField.value ?? null
            : entry.serverValue
          const serverSeedValue = authoritativeField
            ? authoritativeField.seed_value ?? null
            : entry.serverSeedValue

          if (entry.needsRefresh) {
            const entryVersionAdvanced =
              candidate.draft.version !== entry.stagedExpectedVersion
            const matchesOwnPredecessorSave = matchesOwnCommittedDraftTransition(
              queryClient,
              draftConflict.sessionId,
              candidateId,
              entry.fieldKey,
              entry.initialPreconditionVersion ?? entry.stagedExpectedVersion,
              candidate.draft.version,
              serverValue,
              entry.editSeq,
            )
            const canAutoRebase =
              !entry.requiresConfirmation
              && !entry.forcedRequiresConfirmation
              && !isFieldDiscardPending(
                queryClient,
                draftConflict.sessionId,
                candidateId,
                entry.fieldKey,
                entry.editSeq,
              )
              && entryVersionAdvanced
              && Boolean(authoritativeField)
              && (
                areDraftFieldValuesEqual(serverValue, entry.originalBefore ?? null)
                || matchesOwnPredecessorSave
              )

            if (canAutoRebase) {
              nonOverlappingChanges.push(entry.change)
              nonOverlappingBefore.set(entry.fieldKey, serverValue)
              nonOverlappingEditSeqs.set(entry.fieldKey, entry.editSeq)
              recordAuthoritativeFieldBaseline(
                queryClient,
                draftConflict.sessionId,
                candidateId,
                entry.fieldKey,
                { kind: 'draft', version: candidate.draft.version },
                serverValue,
                entry.editSeq,
              )
              const hub = getSessionHub(queryClient, draftConflict.sessionId)
              const persistedConflict = hub?.persisted?.drafts.get(candidateId)
              const persistedEntry = persistedConflict?.fields.get(entry.fieldKey)
              if (
                persistedConflict
                && persistedEntry
                && persistedEntry.needsRefresh
                && persistedEntry.editSeq <= entry.editSeq
              ) {
                persistedConflict.fields.delete(entry.fieldKey)
                if (persistedConflict.fields.size === 0) {
                  hub?.persisted?.drafts.delete(candidateId)
                }
              }
            } else {
              nextFields.set(entry.fieldKey, {
                ...entry,
                serverValue,
                serverSeedValue,
                serverDirty: authoritativeField?.dirty ?? entry.serverDirty,
                serverStaleValidation:
                  authoritativeField?.stale_validation ?? entry.serverStaleValidation,
                needsRefresh: false,
                requiresConfirmation: true,
                stagedExpectedVersion: candidate.draft.version,
                decisionToken: allocateDecisionToken(),
              })
              promotedToDecision = true
            }
            conflictsMutated = true
          } else {
            nextFields.set(entry.fieldKey, {
              ...entry,
              serverValue,
              serverSeedValue,
              serverDirty: authoritativeField?.dirty ?? entry.serverDirty,
              serverStaleValidation:
                authoritativeField?.stale_validation ?? entry.serverStaleValidation,
              stagedExpectedVersion: candidate.draft.version,
              decisionToken: candidateVersionChanged
                ? allocateDecisionToken()
                : entry.decisionToken,
            })
            conflictsMutated = true
          }
        }

        if (nextFields.size > 0) {
          conflictedDraftsRef.current.set(candidateId, {
            ...draftConflict,
            draftId: allConflictFieldsReconciled ? candidate.draft.draft_id : draftConflict.draftId,
            expectedVersion: allConflictFieldsReconciled
              ? candidate.draft.version
              : draftConflict.expectedVersion,
            fields: nextFields,
          })
        } else {
          conflictedDraftsRef.current.delete(candidateId)
        }

        if (nonOverlappingChanges.length > 0) {
          recoveredDraftsByCandidate.set(candidateId, {
            sessionId: draftConflict.sessionId,
            draftId: candidate.draft.draft_id,
            version: candidate.draft.version,
            changes: nonOverlappingChanges,
            beforeValues: nonOverlappingBefore,
            editSeqs: nonOverlappingEditSeqs,
          })
          pendingMutated = true
        }
      }

      // 2) Reconcile pre-existing pending draft edits at their ORIGINAL
      // expectedVersion BEFORE merging recovered non-overlapping edits.
      for (const [candidateId, pendingDraft] of Array.from(pendingDraftsRef.current.entries())) {
        if (options.candidateIds && !options.candidateIds.has(candidateId)) {
          continue
        }
        const candidate = candidatesById.get(candidateId)
        if (!candidate || candidate.draft.version === pendingDraft.expectedVersion) {
          continue
        }
        if (
          pendingDraft.expectedVersion !== null
          && candidate.draft.version !== null
          && candidate.draft.version < pendingDraft.expectedVersion
        ) {
          continue
        }

        const remainingChanges = new Map<string, CurationDraftFieldChange>()
        const remainingBefore = new Map<string, unknown>()
        const remainingEditSeqs = new Map<string, number>()
        const remainingFieldExpectedVersions = new Map<string, number | null>()
        const newlyConflicted = new Map<string, ConflictedDraftFieldEntry>()
        let allRemainingVerified = true

        for (const [fieldKey, change] of pendingDraft.fieldChanges.entries()) {
          const queuedSeq = pendingDraft.editSeqs?.get(fieldKey) ?? allocateEditSeq()
          if (
            queuedSeq
            <= getResolvedFieldSeq(queryClient, pendingDraft.sessionId, candidateId, fieldKey)
          ) {
            pendingMutated = true
            continue
          }
          const queuedBefore = pendingDraft.beforeValues.get(fieldKey) ?? null
          const fieldExpectedVersion =
            pendingDraft.fieldExpectedVersions?.get(fieldKey) ?? pendingDraft.expectedVersion
          // Preserve fields whose own original expectedVersion already matches (or exceeds)
          // this snapshot so a mixed-version persisted queue never reconciles a newer sibling
          // against its own cached optimistic value.
          if (
            fieldExpectedVersion === candidate.draft.version
            || (
              fieldExpectedVersion !== null
              && candidate.draft.version !== null
              && candidate.draft.version < fieldExpectedVersion
            )
          ) {
            remainingChanges.set(fieldKey, change)
            remainingBefore.set(fieldKey, queuedBefore)
            remainingEditSeqs.set(fieldKey, queuedSeq)
            remainingFieldExpectedVersions.set(fieldKey, fieldExpectedVersion)
            if (fieldExpectedVersion !== candidate.draft.version) {
              allRemainingVerified = false
            }
            continue
          }
          const authoritativeField = findCandidateField(candidate, fieldKey)
          if (
            !authoritativeField
            || (
              !options.fromAuthoritativeFetch
              && isFieldOptimisticOverlay(optimisticFields, candidate, fieldKey, authoritativeField)
            )
          ) {
            remainingChanges.set(fieldKey, change)
            remainingBefore.set(fieldKey, queuedBefore)
            remainingEditSeqs.set(fieldKey, queuedSeq)
            remainingFieldExpectedVersions.set(fieldKey, fieldExpectedVersion)
            allRemainingVerified = false
            continue
          }
          const serverValue = authoritativeField.value ?? null
          if (!areDraftFieldValuesEqual(serverValue, queuedBefore)) {
            newlyConflicted.set(fieldKey, {
              fieldKey,
              change,
              originalBefore: queuedBefore,
              serverValue,
              serverSeedValue: authoritativeField.seed_value ?? null,
              serverDirty: authoritativeField.dirty,
              serverStaleValidation: authoritativeField.stale_validation,
              needsRefresh: false,
              requiresConfirmation: true,
              stagedExpectedVersion: candidate.draft.version,
              decisionToken: allocateDecisionToken(),
              editSeq: queuedSeq,
            })
            conflictsMutated = true
            promotedToDecision = true
            pendingMutated = true
          } else {
            remainingChanges.set(fieldKey, change)
            remainingBefore.set(fieldKey, serverValue)
            remainingEditSeqs.set(fieldKey, queuedSeq)
            remainingFieldExpectedVersions.set(fieldKey, candidate.draft.version)
            recordAuthoritativeFieldBaseline(
              queryClient,
              pendingDraft.sessionId,
              candidateId,
              fieldKey,
              { kind: 'draft', version: candidate.draft.version },
              serverValue,
              queuedSeq,
            )
          }
        }

        if (newlyConflicted.size > 0) {
          const existingConflict = conflictedDraftsRef.current.get(candidateId)
          const mergedFields = new Map(existingConflict?.fields ?? [])
          for (const [fieldKey, entry] of newlyConflicted.entries()) {
            const prior = mergedFields.get(fieldKey)
            if (prior && prior.editSeq > entry.editSeq) {
              mergedFields.set(fieldKey, {
                ...prior,
                serverValue: entry.serverValue,
                serverSeedValue: entry.serverSeedValue,
                serverDirty: entry.serverDirty,
                serverStaleValidation: entry.serverStaleValidation,
                needsRefresh: false,
                requiresConfirmation: true,
                stagedExpectedVersion: candidate.draft.version,
                decisionToken: allocateDecisionToken(),
              })
            } else {
              mergedFields.set(fieldKey, entry)
            }
          }
          conflictedDraftsRef.current.set(candidateId, {
            sessionId: pendingDraft.sessionId,
            candidateId,
            draftId: candidate.draft.draft_id,
            expectedVersion: candidate.draft.version,
            fields: mergedFields,
          })
        }

        let nextExpectedVersion: number | null = allRemainingVerified
          ? candidate.draft.version
          : pendingDraft.expectedVersion
        if (!allRemainingVerified && remainingFieldExpectedVersions.size > 0) {
          let minRemaining: number | null = null
          for (const v of remainingFieldExpectedVersions.values()) {
            if (v !== null) {
              minRemaining = minRemaining === null ? v : Math.min(minRemaining, v)
            }
          }
          if (minRemaining !== null) {
            nextExpectedVersion = minRemaining
          }
        }
        upsertPendingDraft(pendingDraftsRef.current, {
          ...pendingDraft,
          draftId: allRemainingVerified ? candidate.draft.draft_id : pendingDraft.draftId,
          expectedVersion: nextExpectedVersion,
          fieldChanges: remainingChanges,
          beforeValues: remainingBefore,
          editSeqs: remainingEditSeqs,
          fieldExpectedVersions: remainingFieldExpectedVersions,
        })
      }

      // Now safely merge recovered non-overlapping draft edits into pendingDraftsRef.
      for (const [candidateId, recovered] of recoveredDraftsByCandidate.entries()) {
        const existingPending = pendingDraftsRef.current.get(candidateId)
        upsertPendingDraft(
          pendingDraftsRef.current,
          mergePendingFieldChanges(
            existingPending
              ? {
                  ...existingPending,
                  draftId: recovered.draftId,
                  expectedVersion: recovered.version,
                }
              : {
                  sessionId: recovered.sessionId,
                  candidateId,
                  draftId: recovered.draftId,
                  expectedVersion: recovered.version,
                  fieldChanges: new Map<string, CurationDraftFieldChange>(),
                  beforeValues: new Map<string, unknown>(),
                  editSeqs: new Map<string, number>(),
                },
            recovered.changes,
            recovered.beforeValues,
            recovered.editSeqs,
          ),
        )
      }

      // 3) Reconcile ALL envelope conflicts against the untouched authoritative snapshot.
      for (const [candidateId, envelopeConflict] of Array.from(
        conflictedEnvelopesRef.current.entries(),
      )) {
        if (options.candidateIds && !options.candidateIds.has(candidateId)) {
          continue
        }
        const candidate = candidatesById.get(candidateId)
        const projectionRef = candidate?.projection_ref
        if (!candidate || !projectionRef || envelopeConflict.fields.size === 0) {
          continue
        }
        // Never regress a conflict to an older stale snapshot on the same envelope.
        if (
          projectionRef.envelope_id === envelopeConflict.envelopeId
          && projectionRef.envelope_revision < envelopeConflict.expectedRevision
        ) {
          continue
        }
        const projectionChanged =
          projectionRef.envelope_id !== envelopeConflict.envelopeId
          || projectionRef.object_id !== envelopeConflict.objectId
          || projectionRef.envelope_revision !== envelopeConflict.expectedRevision
        const hasNeedsRefresh = Array.from(envelopeConflict.fields.values()).some(
          (entry) => entry.needsRefresh,
        )
        if (!projectionChanged && !(options.fromAuthoritativeFetch && hasNeedsRefresh)) {
          continue
        }

        const nextFields = new Map<string, ConflictedEnvelopeFieldEntry>()
        const nonOverlappingPatches: PendingEnvelopeFieldPatch[] = []
        let allConflictFieldsReconciled = true

        for (const entry of envelopeConflict.fields.values()) {
          if (
            entry.editSeq
            <= getResolvedFieldSeq(
              queryClient,
              envelopeConflict.sessionId,
              candidateId,
              entry.fieldKey,
            )
          ) {
            conflictsMutated = true
            continue
          }
          const authoritativeField = findCandidateField(candidate, entry.fieldKey)
          if (
            !options.fromAuthoritativeFetch
            && isFieldOptimisticOverlay(optimisticFields, candidate, entry.fieldKey, authoritativeField)
          ) {
            nextFields.set(entry.fieldKey, entry)
            allConflictFieldsReconciled = false
            continue
          }
          const fieldPath = authoritativeField
            ? resolveEnvelopeFieldPath(authoritativeField)
            : entry.fieldPath
          const serverValue = authoritativeField
            ? authoritativeField.value ?? null
            : entry.serverValue
          const serverSeedValue = authoritativeField
            ? authoritativeField.seed_value ?? null
            : entry.serverSeedValue
          const rebasedPatch: PendingEnvelopeFieldPatch = {
            ...entry.patch,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            fieldPath,
            expectedRevision: projectionRef.envelope_revision,
            before: serverValue,
            editSeq: entry.editSeq,
          }

          if (entry.needsRefresh) {
            const entryRevisionAdvanced =
              projectionRef.envelope_id !== entry.patch.envelopeId
              || projectionRef.object_id !== entry.patch.objectId
              || projectionRef.envelope_revision !== entry.stagedExpectedRevision
            const matchesOwnPredecessorSave = matchesOwnCommittedEnvelopeTransition(
              queryClient,
              envelopeConflict.sessionId,
              candidateId,
              entry.fieldKey,
              projectionRef.envelope_id,
              entry.initialPreconditionRevision ?? entry.stagedExpectedRevision,
              projectionRef.envelope_revision,
              serverValue,
              entry.editSeq,
            )
            const canAutoRebase =
              !entry.requiresConfirmation
              && !entry.forcedRequiresConfirmation
              && !isFieldDiscardPending(
                queryClient,
                envelopeConflict.sessionId,
                candidateId,
                entry.fieldKey,
                entry.editSeq,
              )
              && entryRevisionAdvanced
              && Boolean(authoritativeField)
              && (
                areDraftFieldValuesEqual(serverValue, entry.originalBefore ?? null)
                || matchesOwnPredecessorSave
              )

            if (canAutoRebase) {
              nonOverlappingPatches.push(rebasedPatch)
              recordAuthoritativeFieldBaseline(
                queryClient,
                envelopeConflict.sessionId,
                candidateId,
                entry.fieldKey,
                {
                  kind: 'envelope',
                  envelopeId: projectionRef.envelope_id,
                  revision: projectionRef.envelope_revision,
                },
                serverValue,
                entry.editSeq,
              )
              const hub = getSessionHub(queryClient, envelopeConflict.sessionId)
              const persistedConflict = hub?.persisted?.envelopes.get(candidateId)
              const persistedEntry = persistedConflict?.fields.get(entry.fieldKey)
              if (
                persistedConflict
                && persistedEntry
                && persistedEntry.needsRefresh
                && persistedEntry.editSeq <= entry.editSeq
              ) {
                persistedConflict.fields.delete(entry.fieldKey)
                if (persistedConflict.fields.size === 0) {
                  hub?.persisted?.envelopes.delete(candidateId)
                }
              }
            } else {
              nextFields.set(entry.fieldKey, {
                ...entry,
                fieldPath,
                patch: rebasedPatch,
                serverValue,
                serverSeedValue,
                serverDirty: authoritativeField?.dirty ?? entry.serverDirty,
                serverStaleValidation:
                  authoritativeField?.stale_validation ?? entry.serverStaleValidation,
                needsRefresh: false,
                requiresConfirmation: true,
                stagedExpectedRevision: projectionRef.envelope_revision,
                decisionToken: allocateDecisionToken(),
              })
              promotedToDecision = true
            }
            conflictsMutated = true
          } else {
            nextFields.set(entry.fieldKey, {
              ...entry,
              fieldPath,
              patch: rebasedPatch,
              serverValue,
              serverSeedValue,
              serverDirty: authoritativeField?.dirty ?? entry.serverDirty,
              serverStaleValidation:
                authoritativeField?.stale_validation ?? entry.serverStaleValidation,
              stagedExpectedRevision: projectionRef.envelope_revision,
              decisionToken: projectionChanged
                ? allocateDecisionToken()
                : entry.decisionToken,
            })
            conflictsMutated = true
          }
        }

        if (nextFields.size > 0) {
          conflictedEnvelopesRef.current.set(candidateId, {
            ...envelopeConflict,
            envelopeId: allConflictFieldsReconciled
              ? projectionRef.envelope_id
              : envelopeConflict.envelopeId,
            objectId: allConflictFieldsReconciled
              ? projectionRef.object_id
              : envelopeConflict.objectId,
            expectedRevision: allConflictFieldsReconciled
              ? projectionRef.envelope_revision
              : envelopeConflict.expectedRevision,
            fields: nextFields,
          })
        } else {
          conflictedEnvelopesRef.current.delete(candidateId)
        }

        if (nonOverlappingPatches.length > 0) {
          recoveredEnvelopesByCandidate.set(candidateId, {
            sessionId: envelopeConflict.sessionId,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            revision: projectionRef.envelope_revision,
            patches: nonOverlappingPatches,
          })
          pendingMutated = true
        }
      }

      // 4) Reconcile pre-existing pending envelope patches at their ORIGINAL
      // expectedRevision BEFORE merging recovered non-overlapping patches.
      for (const [candidateId, pendingEnvelope] of Array.from(
        pendingEnvelopesRef.current.entries(),
      )) {
        if (options.candidateIds && !options.candidateIds.has(candidateId)) {
          continue
        }
        const candidate = candidatesById.get(candidateId)
        const projectionRef = candidate?.projection_ref
        if (!candidate || !projectionRef) {
          continue
        }
        if (
          projectionRef.envelope_id === pendingEnvelope.envelopeId
          && projectionRef.envelope_revision < pendingEnvelope.expectedRevision
        ) {
          continue
        }
        const projectionChanged =
          projectionRef.envelope_id !== pendingEnvelope.envelopeId
          || projectionRef.object_id !== pendingEnvelope.objectId
          || projectionRef.envelope_revision !== pendingEnvelope.expectedRevision
        if (!projectionChanged) {
          continue
        }

        const remainingPatches = new Map<string, PendingEnvelopeFieldPatch>()
        const newlyConflicted = new Map<string, ConflictedEnvelopeFieldEntry>()
        let allRemainingVerified = true

        for (const patch of pendingEnvelope.fieldPatches.values()) {
          const patchSeq = patch.editSeq ?? allocateEditSeq()
          if (
            patchSeq
            <= getResolvedFieldSeq(
              queryClient,
              pendingEnvelope.sessionId,
              candidateId,
              patch.fieldKey,
            )
          ) {
            pendingMutated = true
            continue
          }
          // Preserve patches whose own original expectedRevision already matches (or exceeds)
          // this snapshot so a mixed-revision persisted queue never reconciles a newer sibling
          // against its own cached optimistic value.
          if (
            patch.envelopeId === projectionRef.envelope_id
            && patch.objectId === projectionRef.object_id
            && (
              patch.expectedRevision === projectionRef.envelope_revision
              || projectionRef.envelope_revision < patch.expectedRevision
            )
          ) {
            remainingPatches.set(patch.fieldPath, patch)
            if (patch.expectedRevision !== projectionRef.envelope_revision) {
              allRemainingVerified = false
            }
            continue
          }
          const authoritativeField = findCandidateField(candidate, patch.fieldKey)
          if (
            !authoritativeField
            || (
              !options.fromAuthoritativeFetch
              && isFieldOptimisticOverlay(optimisticFields, candidate, patch.fieldKey, authoritativeField)
            )
          ) {
            remainingPatches.set(patch.fieldPath, patch)
            allRemainingVerified = false
            continue
          }
          const fieldPath = resolveEnvelopeFieldPath(authoritativeField)
          const serverValue = authoritativeField.value ?? null
          const rebasedPatch: PendingEnvelopeFieldPatch = {
            ...patch,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            fieldPath,
            expectedRevision: projectionRef.envelope_revision,
            before: serverValue,
            editSeq: patchSeq,
          }
          if (!areDraftFieldValuesEqual(serverValue, patch.before ?? null)) {
            newlyConflicted.set(patch.fieldKey, {
              fieldKey: patch.fieldKey,
              fieldPath,
              patch: rebasedPatch,
              originalBefore: patch.before ?? null,
              serverValue,
              serverSeedValue: authoritativeField.seed_value ?? null,
              serverDirty: authoritativeField.dirty,
              serverStaleValidation: authoritativeField.stale_validation,
              needsRefresh: false,
              requiresConfirmation: true,
              stagedExpectedRevision: projectionRef.envelope_revision,
              decisionToken: allocateDecisionToken(),
              editSeq: patchSeq,
            })
            conflictsMutated = true
            promotedToDecision = true
            pendingMutated = true
          } else {
            remainingPatches.set(fieldPath, rebasedPatch)
            recordAuthoritativeFieldBaseline(
              queryClient,
              pendingEnvelope.sessionId,
              candidateId,
              patch.fieldKey,
              {
                kind: 'envelope',
                envelopeId: projectionRef.envelope_id,
                revision: projectionRef.envelope_revision,
              },
              serverValue,
              patchSeq,
            )
          }
        }

        if (newlyConflicted.size > 0) {
          const existingConflict = conflictedEnvelopesRef.current.get(candidateId)
          const mergedFields = new Map(existingConflict?.fields ?? [])
          for (const [fieldKey, entry] of newlyConflicted.entries()) {
            const prior = mergedFields.get(fieldKey)
            if (prior && prior.editSeq > entry.editSeq) {
              mergedFields.set(fieldKey, {
                ...prior,
                fieldPath: entry.fieldPath,
                patch: {
                  ...prior.patch,
                  envelopeId: projectionRef.envelope_id,
                  objectId: projectionRef.object_id,
                  fieldPath: entry.fieldPath,
                  expectedRevision: projectionRef.envelope_revision,
                  before: entry.serverValue,
                },
                serverValue: entry.serverValue,
                serverSeedValue: entry.serverSeedValue,
                serverDirty: entry.serverDirty,
                serverStaleValidation: entry.serverStaleValidation,
                needsRefresh: false,
                requiresConfirmation: true,
                stagedExpectedRevision: projectionRef.envelope_revision,
                decisionToken: allocateDecisionToken(),
              })
            } else {
              mergedFields.set(fieldKey, entry)
            }
          }
          conflictedEnvelopesRef.current.set(candidateId, {
            sessionId: pendingEnvelope.sessionId,
            candidateId,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            expectedRevision: projectionRef.envelope_revision,
            fields: mergedFields,
          })
        }

        let nextExpectedRevision = allRemainingVerified
          ? projectionRef.envelope_revision
          : pendingEnvelope.expectedRevision
        if (!allRemainingVerified && remainingPatches.size > 0) {
          let minRev: number | null = null
          for (const p of remainingPatches.values()) {
            minRev = minRev === null ? p.expectedRevision : Math.min(minRev, p.expectedRevision)
          }
          if (minRev !== null) {
            nextExpectedRevision = minRev
          }
        }
        upsertPendingEnvelope(pendingEnvelopesRef.current, {
          ...pendingEnvelope,
          envelopeId: allRemainingVerified
            ? projectionRef.envelope_id
            : pendingEnvelope.envelopeId,
          objectId: allRemainingVerified ? projectionRef.object_id : pendingEnvelope.objectId,
          expectedRevision: nextExpectedRevision,
          fieldPatches: remainingPatches,
        })
      }

      // Now safely merge recovered non-overlapping envelope patches into pendingEnvelopesRef.
      for (const [candidateId, recovered] of recoveredEnvelopesByCandidate.entries()) {
        const existingPending = pendingEnvelopesRef.current.get(candidateId)
        upsertPendingEnvelope(
          pendingEnvelopesRef.current,
          mergePendingEnvelopePatches(
            existingPending
              ? updatePendingEnvelopeRevision(existingPending, recovered.revision)
              : {
                  sessionId: recovered.sessionId,
                  candidateId,
                  envelopeId: recovered.envelopeId,
                  objectId: recovered.objectId,
                  expectedRevision: recovered.revision,
                  fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
                },
            recovered.patches,
          ),
        )
      }

      // 5) Update tracked authoritative versions/revisions AFTER reconciliation.
      for (const candidate of authoritativeWorkspace.candidates) {
        if (options.candidateIds && !options.candidateIds.has(candidate.candidate_id)) {
          continue
        }
        draftVersionsRef.current.set(candidate.candidate_id, candidate.draft.version)
        const projectionRef = candidate.projection_ref
        if (projectionRef) {
          envelopeRevisionsRef.current.set(
            projectionRef.envelope_id,
            Math.max(
              projectionRef.envelope_revision,
              envelopeRevisionsRef.current.get(projectionRef.envelope_id) ?? 0,
            ),
          )
        }
      }

      return {
        conflictsMutated,
        pendingMutated,
        promotedToDecision,
        recoveredCandidateIds: Array.from(
          new Set([
            ...recoveredDraftsByCandidate.keys(),
            ...recoveredEnvelopesByCandidate.keys(),
          ]),
        ),
      }
    },
    [queryClient],
  )

  // Scope conflict and queue state to the active session and reconcile external
  // workspace replacements against untouched authoritative snapshots.
  useEffect(() => {
    const incomingSessionId = workspace.session.session_id
    if (incomingSessionId !== activeSessionIdRef.current) {
      const previousSessionId = activeSessionIdRef.current
      persistConflictsForWorkspace(latestWorkspaceRef.current)
      clearTimer()
      pendingDraftsRef.current = new Map()
      inFlightDraftsRef.current = new Map()
      pendingEnvelopesRef.current = new Map()
      inFlightEnvelopesRef.current = new Map()
      rejectedFieldsRef.current = new Map()
      localResolvedFieldSeqsRef.current = new Map()
      activeSessionIdRef.current = incomingSessionId
      const previousHub = getSessionHub(queryClient, previousSessionId)
      if (previousHub?.activeListener?.mountId === mountIdRef.current) {
        previousHub.activeListener = null
      }
      evictSessionHubIfSettled(queryClient, previousSessionId)
      latestWorkspaceRef.current = workspace
      lastSelfWrittenWorkspaceRef.current = null
      const incomingHub = getOrCreateSessionHub(queryClient, incomingSessionId)
      incomingHub.activeOwnerId = mountIdRef.current
      setHasHubInFlight(hasPredecessorHubInFlight(queryClient, incomingSessionId, mountIdRef.current))

      const persisted = readPersistedConflicts(queryClient, incomingSessionId)
      if (persisted) {
        conflictedDraftsRef.current = cloneConflictedDraftsMap(persisted.drafts)
        conflictedEnvelopesRef.current = cloneConflictedEnvelopesMap(persisted.envelopes)
        if (persisted.pendingDrafts) {
          pendingDraftsRef.current = clonePendingDraftsMap(persisted.pendingDrafts)
        }
        if (persisted.pendingEnvelopes) {
          pendingEnvelopesRef.current = clonePendingEnvelopesMap(persisted.pendingEnvelopes)
        }
        draftVersionsRef.current = new Map(persisted.draftVersions)
        envelopeRevisionsRef.current = new Map(persisted.envelopeRevisions)
        nonConflictWarningRef.current =
          persisted.pendingWarning
          ?? (persisted.warning && !CONFLICT_ONLY_WARNINGS.has(persisted.warning)
            ? persisted.warning
            : null)
        setWarningTracked(persisted.warning)
      } else {
        conflictedDraftsRef.current = new Map()
        conflictedEnvelopesRef.current = new Map()
        draftVersionsRef.current = new Map(
          workspace.candidates.map((candidate) => [candidate.candidate_id, candidate.draft.version]),
        )
        const nextEnvelopes = new Map<string, number>()
        for (const candidate of workspace.candidates) {
          const ref = candidate.projection_ref
          if (ref) {
            nextEnvelopes.set(
              ref.envelope_id,
              Math.max(ref.envelope_revision, nextEnvelopes.get(ref.envelope_id) ?? 0),
            )
          }
        }
        envelopeRevisionsRef.current = nextEnvelopes
        nonConflictWarningRef.current = null
        setWarningTracked(null)
      }
      syncQueueAndConflictState()
      return
    }

    latestWorkspaceRef.current = workspace
    if (
      selfWrittenWorkspacesRef.current.has(workspace)
      || isSameWorkspaceSnapshot(lastSelfWrittenWorkspaceRef.current, workspace)
    ) {
      selfWrittenWorkspacesRef.current.add(workspace)
      persistConflictsForWorkspace(workspace)
      return
    }
    lastSelfWrittenWorkspaceRef.current = null

    const { conflictsMutated, pendingMutated, promotedToDecision, recoveredCandidateIds } =
      reconcileAuthoritativeWorkspace(workspace, { fromAuthoritativeFetch: false })

    if (conflictsMutated || pendingMutated) {
      syncQueueAndConflictState()
    }
    if (promotedToDecision) {
      setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
    } else if (conflictsMutated && !hasAnyConflicts()) {
      syncWarningAfterResolution()
    }
    if (recoveredCandidateIds.length > 0) {
      requestAutosaveSchedule(recoveredCandidateIds[0])
    }

    if (hasAnyPending() || hasAnyConflicts()) {
      let needsReapply = false
      for (const candidate of workspace.candidates) {
        const cid = candidate.candidate_id
        const pd = pendingDraftsRef.current.get(cid)
        if (pd) {
          for (const change of pd.fieldChanges.values()) {
            const field = findCandidateField(candidate, change.field_key)
            if (
              field
              && !areDraftFieldValuesEqual(
                field.value ?? null,
                resolveChangeLocalValue(change, field.seed_value),
              )
            ) {
              needsReapply = true
              break
            }
          }
        }
        const cd = conflictedDraftsRef.current.get(cid)
        if (!needsReapply && cd) {
          for (const entry of cd.fields.values()) {
            const field = findCandidateField(candidate, entry.fieldKey)
            if (
              field
              && !areDraftFieldValuesEqual(
                field.value ?? null,
                resolveChangeLocalValue(entry.change, field.seed_value),
              )
            ) {
              needsReapply = true
              break
            }
          }
        }
        const pe = pendingEnvelopesRef.current.get(cid)
        if (!needsReapply && pe) {
          for (const patch of pe.fieldPatches.values()) {
            const field = findCandidateField(candidate, patch.fieldKey)
            if (field && !areDraftFieldValuesEqual(field.value ?? null, patch.value ?? null)) {
              needsReapply = true
              break
            }
          }
        }
        const ce = conflictedEnvelopesRef.current.get(cid)
        if (!needsReapply && ce) {
          for (const entry of ce.fields.values()) {
            const field = findCandidateField(candidate, entry.fieldKey)
            if (
              field
              && !areDraftFieldValuesEqual(field.value ?? null, entry.patch.value ?? null)
            ) {
              needsReapply = true
              break
            }
          }
        }
        if (needsReapply) {
          break
        }
      }

      if (needsReapply) {
        commitWorkspace(reapplyUnsavedChangesToWorkspace(workspace))
      } else {
        persistConflictsForWorkspace(workspace)
      }
    }
  }, [
    clearTimer,
    commitWorkspace,
    hasAnyConflicts,
    hasAnyPending,
    persistConflictsForWorkspace,
    queryClient,
    reapplyUnsavedChangesToWorkspace,
    reconcileAuthoritativeWorkspace,
    requestAutosaveSchedule,
    setWarningTracked,
    syncQueueAndConflictState,
    syncWarningAfterResolution,
    workspace,
  ])

  useEffect(() => {
    sessionStatusRef.current = session.status
  }, [session.status])

  const dirtyFieldKeys = useMemo(
    () =>
      activeCandidate?.draft.fields
        .filter((field) => field.dirty)
        .map((field) => field.field_key) ?? [],
    [activeCandidate],
  )

  const advancePendingBaselinesForCommittedFields = useCallback(
    (
      committedFields: CommittedPredecessorField[] | undefined,
    ): { conflictsRecovered: boolean; recoveredCandidateIds: string[] } => {
      if (!committedFields || committedFields.length === 0) {
        return { conflictsRecovered: false, recoveredCandidateIds: [] }
      }
      let conflictsRecovered = false
      const recoveredCandidateIds = new Set<string>()

      for (const cf of committedFields) {
        if (cf.envelopeId === null) {
          const pendingDraft = pendingDraftsRef.current.get(cf.candidateId)
          if (pendingDraft && pendingDraft.fieldChanges.has(cf.fieldKey)) {
            const queuedSeq = pendingDraft.editSeqs?.get(cf.fieldKey)
            const isNewer =
              cf.editSeq === undefined || queuedSeq === undefined || queuedSeq > cf.editSeq
            const queuedVersion =
              pendingDraft.fieldExpectedVersions?.get(cf.fieldKey) ?? pendingDraft.expectedVersion
            const matchesStalePrecondition =
              queuedVersion === cf.previousVersion
              || (
                queuedVersion !== null
                && cf.previousVersion !== null
                && queuedVersion <= cf.previousVersion
              )
            if (isNewer && matchesStalePrecondition) {
              const nextBeforeValues = new Map(pendingDraft.beforeValues)
              nextBeforeValues.set(cf.fieldKey, cf.committedValue)
              upsertPendingDraft(pendingDraftsRef.current, {
                ...pendingDraft,
                beforeValues: nextBeforeValues,
              })
            }
          }

          // If a newer in-flight edit on this same field received 409 BEFORE our
          // own preceding save response arrived and temporarily isolated itself
          // against cf.committedValue at cf.nextVersion, this confirmation proves
          // the intervening transition was our own save — recover it cleanly.
          const draftConflict = conflictedDraftsRef.current.get(cf.candidateId)
          const conflictEntry = draftConflict?.fields.get(cf.fieldKey)
          if (
            draftConflict
            && conflictEntry
            && !conflictEntry.needsRefresh
            && !conflictEntry.forcedRequiresConfirmation
            && cf.previousVersion !== null
            && cf.nextVersion !== null
            && (conflictEntry.initialPreconditionVersion ?? null) === cf.previousVersion
            && conflictEntry.stagedExpectedVersion === cf.nextVersion
            && (cf.editSeq === undefined || conflictEntry.editSeq > cf.editSeq)
            && !isFieldDiscardPending(
              queryClient,
              draftConflict.sessionId,
              cf.candidateId,
              cf.fieldKey,
              conflictEntry.editSeq,
            )
            && areDraftFieldValuesEqual(conflictEntry.serverValue, cf.committedValue)
          ) {
            const remainingConflictFields = new Map(draftConflict.fields)
            remainingConflictFields.delete(cf.fieldKey)
            if (remainingConflictFields.size > 0) {
              conflictedDraftsRef.current.set(cf.candidateId, {
                ...draftConflict,
                fields: remainingConflictFields,
              })
            } else {
              conflictedDraftsRef.current.delete(cf.candidateId)
            }
            const existingPending = pendingDraftsRef.current.get(cf.candidateId)
            const beforeMap = new Map<string, unknown>([[cf.fieldKey, cf.committedValue]])
            const seqMap = new Map<string, number>([[cf.fieldKey, conflictEntry.editSeq]])
            const verMap = new Map<string, number | null>([[cf.fieldKey, cf.nextVersion]])
            upsertPendingDraft(
              pendingDraftsRef.current,
              mergePendingFieldChanges(
                existingPending
                  ? { ...existingPending, draftId: draftConflict.draftId, expectedVersion: cf.nextVersion }
                  : {
                      sessionId: draftConflict.sessionId,
                      candidateId: cf.candidateId,
                      draftId: draftConflict.draftId,
                      expectedVersion: cf.nextVersion,
                      fieldChanges: new Map<string, CurationDraftFieldChange>(),
                      beforeValues: new Map<string, unknown>(),
                      editSeqs: new Map<string, number>(),
                      fieldExpectedVersions: new Map<string, number | null>(),
                    },
                [conflictEntry.change],
                beforeMap,
                seqMap,
                verMap,
              ),
            )
            recordAuthoritativeFieldBaseline(
              queryClient,
              draftConflict.sessionId,
              cf.candidateId,
              cf.fieldKey,
              { kind: 'draft', version: cf.nextVersion },
              cf.committedValue,
              conflictEntry.editSeq,
            )
            conflictsRecovered = true
            recoveredCandidateIds.add(cf.candidateId)
          }
          continue
        }

        const pendingEnvelope = pendingEnvelopesRef.current.get(cf.candidateId)
        if (pendingEnvelope && cf.previousRevision !== null) {
          let updatedEnvelope = false
          const nextPatches = new Map(pendingEnvelope.fieldPatches)
          for (const [path, queuedPatch] of pendingEnvelope.fieldPatches.entries()) {
            if (
              queuedPatch.fieldKey === cf.fieldKey
              && queuedPatch.envelopeId === cf.envelopeId
              && queuedPatch.expectedRevision <= cf.previousRevision
              && (cf.editSeq === undefined || queuedPatch.editSeq === undefined || queuedPatch.editSeq > cf.editSeq)
            ) {
              nextPatches.set(path, {
                ...queuedPatch,
                before: cf.committedValue,
              })
              updatedEnvelope = true
            }
          }
          if (updatedEnvelope) {
            upsertPendingEnvelope(pendingEnvelopesRef.current, {
              ...pendingEnvelope,
              fieldPatches: nextPatches,
            })
          }
        }

        const envelopeConflict = conflictedEnvelopesRef.current.get(cf.candidateId)
        const conflictEntry = envelopeConflict?.fields.get(cf.fieldKey)
        if (
          envelopeConflict
          && conflictEntry
          && !conflictEntry.needsRefresh
          && !conflictEntry.forcedRequiresConfirmation
          && cf.previousRevision !== null
          && cf.nextRevision !== null
          && conflictEntry.initialPreconditionEnvelopeId === cf.envelopeId
          && conflictEntry.initialPreconditionRevision === cf.previousRevision
          && conflictEntry.stagedExpectedRevision === cf.nextRevision
          && (cf.editSeq === undefined || conflictEntry.editSeq > cf.editSeq)
          && !isFieldDiscardPending(
            queryClient,
            envelopeConflict.sessionId,
            cf.candidateId,
            cf.fieldKey,
            conflictEntry.editSeq,
          )
          && areDraftFieldValuesEqual(conflictEntry.serverValue, cf.committedValue)
        ) {
          const remainingConflictFields = new Map(envelopeConflict.fields)
          remainingConflictFields.delete(cf.fieldKey)
          if (remainingConflictFields.size > 0) {
            conflictedEnvelopesRef.current.set(cf.candidateId, {
              ...envelopeConflict,
              fields: remainingConflictFields,
            })
          } else {
            conflictedEnvelopesRef.current.delete(cf.candidateId)
          }
          const existingPending = pendingEnvelopesRef.current.get(cf.candidateId)
          const rebasedPatch: PendingEnvelopeFieldPatch = {
            ...conflictEntry.patch,
            envelopeId: cf.envelopeId,
            expectedRevision: cf.nextRevision,
            before: cf.committedValue,
            editSeq: conflictEntry.editSeq,
          }
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            mergePendingEnvelopePatches(
              existingPending
                ? updatePendingEnvelopeRevision(existingPending, cf.nextRevision)
                : {
                    sessionId: envelopeConflict.sessionId,
                    candidateId: cf.candidateId,
                    envelopeId: cf.envelopeId,
                    objectId: envelopeConflict.objectId,
                    expectedRevision: cf.nextRevision,
                    fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
                  },
              [rebasedPatch],
            ),
          )
          recordAuthoritativeFieldBaseline(
            queryClient,
            envelopeConflict.sessionId,
            cf.candidateId,
            cf.fieldKey,
            {
              kind: 'envelope',
              envelopeId: cf.envelopeId,
              revision: cf.nextRevision,
            },
            cf.committedValue,
            conflictEntry.editSeq,
          )
          conflictsRecovered = true
          recoveredCandidateIds.add(cf.candidateId)
        }
      }

      return {
        conflictsRecovered,
        recoveredCandidateIds: Array.from(recoveredCandidateIds),
      }
    },
    [queryClient],
  )

  const drainBufferedAuthoritativeWorkspaceIfIdle = useCallback(() => {
    if (
      !mountedRef.current
      || inFlightDraftsRef.current.size > 0
      || inFlightEnvelopesRef.current.size > 0
    ) {
      return
    }
    const sessionId = activeSessionIdRef.current
    const hub = getSessionHub(queryClient, sessionId)
    const bufferedWorkspace = hub?.pendingAuthoritativeWorkspace
    if (!hub || !bufferedWorkspace) {
      return
    }
    const bufferedCommittedFields = hub.pendingCommittedFields.splice(
      0,
      hub.pendingCommittedFields.length,
    )
    const bufferedCandidateIds = hub.pendingAuthoritativeCandidateIds
    hub.pendingAuthoritativeWorkspace = null
    hub.pendingAuthoritativeCandidateIds = null
    if (
      bufferedWorkspace.session.session_id !== sessionId
      || wouldRegressScopedCandidates(
        bufferedWorkspace,
        latestWorkspaceRef.current,
        bufferedCandidateIds,
        draftVersionsRef.current,
        envelopeRevisionsRef.current,
        queryClient,
      )
    ) {
      return
    }
    const preRecovered = advancePendingBaselinesForCommittedFields(bufferedCommittedFields)
    const { conflictsMutated, promotedToDecision, recoveredCandidateIds } =
      reconcileAuthoritativeWorkspace(bufferedWorkspace, {
        fromAuthoritativeFetch: true,
        ...(bufferedCandidateIds ? { candidateIds: bufferedCandidateIds } : {}),
      })
    syncQueueAndConflictState()
    commitWorkspace((current) =>
      reapplyUnsavedChangesToWorkspace(
        mergeAuthoritativeCandidatesIntoWorkspace(
          current,
          bufferedWorkspace,
          bufferedCandidateIds,
        ),
      ),
    )
    if (promotedToDecision) {
      setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
    } else if (
      (conflictsMutated || preRecovered.conflictsRecovered)
      && !hasAnyConflicts()
      && !hasAnyRejectedFields()
    ) {
      setWarningTracked(null)
    }
    const allRecovered = Array.from(
      new Set([...preRecovered.recoveredCandidateIds, ...recoveredCandidateIds]),
    )
    if (allRecovered.length > 0) {
      requestAutosaveSchedule(allRecovered[0])
    }
  }, [
    advancePendingBaselinesForCommittedFields,
    commitWorkspace,
    hasAnyConflicts,
    hasAnyRejectedFields,
    queryClient,
    reapplyUnsavedChangesToWorkspace,
    reconcileAuthoritativeWorkspace,
    requestAutosaveSchedule,
    setWarningTracked,
    syncQueueAndConflictState,
  ])

  const isolateDraftConflict = useCallback(
    async (
      candidateId: string,
      conflictedDraft: PendingDraftAutosave,
      options?: FlushOptions & { forceRequiresConfirmation?: boolean },
    ): Promise<boolean> => {
      // Merge any edits queued to the same fields while the PATCH was in flight,
      // leaving newly queued unrelated fields in pendingDraftsRef.
      const existingPending = pendingDraftsRef.current.get(candidateId)
      const mergedChanges = new Map(conflictedDraft.fieldChanges)
      const mergedBefore = new Map(conflictedDraft.beforeValues)
      const mergedEditSeqs = new Map(conflictedDraft.editSeqs ?? [])
      const mergedFieldExpectedVersions = new Map<string, number | null>(
        conflictedDraft.fieldExpectedVersions ?? [],
      )

      if (existingPending) {
        const remainingPendingChanges = new Map(existingPending.fieldChanges)
        const remainingPendingBefore = new Map(existingPending.beforeValues)
        const remainingPendingEditSeqs = new Map(existingPending.editSeqs ?? [])
        const remainingPendingFieldVersions = new Map(existingPending.fieldExpectedVersions ?? [])
        for (const fieldKey of conflictedDraft.fieldChanges.keys()) {
          const newerChange = remainingPendingChanges.get(fieldKey)
          if (newerChange) {
            mergedChanges.set(fieldKey, newerChange)
            const newerSeq = remainingPendingEditSeqs.get(fieldKey)
            if (newerSeq !== undefined) {
              mergedEditSeqs.set(fieldKey, newerSeq)
            }
            remainingPendingChanges.delete(fieldKey)
            remainingPendingBefore.delete(fieldKey)
            remainingPendingEditSeqs.delete(fieldKey)
            remainingPendingFieldVersions.delete(fieldKey)
          }
        }
        upsertPendingDraft(pendingDraftsRef.current, {
          ...existingPending,
          fieldChanges: remainingPendingChanges,
          beforeValues: remainingPendingBefore,
          editSeqs: remainingPendingEditSeqs,
          fieldExpectedVersions: remainingPendingFieldVersions,
        })
      }

      // Immediately isolate the conflicted fields with needsRefresh=true so
      // navigation, unmount, or concurrent flushes cannot auto-resend them
      // while readWorkspace is in flight. If a newer edit was already isolated
      // (higher editSeq), preserve that newer local edit instead of reverting it.
      const existingConflict = conflictedDraftsRef.current.get(candidateId)
      const stagedFields = new Map(existingConflict?.fields ?? [])
      const currentCandidate = latestWorkspaceRef.current.candidates.find(
        (candidate) => candidate.candidate_id === candidateId,
      )
      const incomingStagedFields = new Map<string, ConflictedDraftFieldEntry>()
      let anyExistingFieldUpdated = false
      for (const [fieldKey, change] of mergedChanges.entries()) {
        const priorEntry = stagedFields.get(fieldKey)
        const incomingSeq = mergedEditSeqs.get(fieldKey) ?? 0
        const resolvedSeq = getResolvedFieldSeq(
          queryClient,
          conflictedDraft.sessionId,
          candidateId,
          fieldKey,
        )
        if (incomingSeq <= resolvedSeq) {
          continue
        }
        if (priorEntry && priorEntry.editSeq > incomingSeq) {
          const nextRequiresConfirmation =
            Boolean(options?.forceRequiresConfirmation) || priorEntry.requiresConfirmation
          if (nextRequiresConfirmation !== priorEntry.requiresConfirmation) {
            stagedFields.set(fieldKey, {
              ...priorEntry,
              requiresConfirmation: nextRequiresConfirmation,
            })
            anyExistingFieldUpdated = true
          }
          continue
        }
        const incomingPreconditionVersion =
          mergedFieldExpectedVersions.get(fieldKey) ?? conflictedDraft.expectedVersion
        const priorPreconditionVersion =
          priorEntry?.stagedExpectedVersion ?? existingConflict?.expectedVersion ?? null
        const isStalePreconditionDuplicate = Boolean(
          priorEntry
          && priorEntry.editSeq === incomingSeq
          && !priorEntry.needsRefresh
          && !options?.forceRequiresConfirmation
          && incomingPreconditionVersion !== null
          && priorPreconditionVersion !== null
          && incomingPreconditionVersion < priorPreconditionVersion,
        )
        if (isStalePreconditionDuplicate && priorEntry) {
          // Never downgrade an already-reconciled conflict when an older stale-precondition
          // in-flight duplicate 409 arrives later.
          continue
        }
        const currentField = currentCandidate ? findCandidateField(currentCandidate, fieldKey) : null
        const authoritativeBefore =
          priorEntry !== undefined
            ? priorEntry.originalBefore
            : (mergedBefore.get(fieldKey) ?? null)
        const entry: ConflictedDraftFieldEntry = {
          fieldKey,
          change,
          originalBefore: authoritativeBefore,
          serverValue: priorEntry?.serverValue ?? null,
          serverSeedValue: priorEntry?.serverSeedValue ?? currentField?.seed_value ?? null,
          serverDirty: priorEntry?.serverDirty ?? false,
          serverStaleValidation: priorEntry?.serverStaleValidation ?? false,
          needsRefresh: true,
          requiresConfirmation:
            Boolean(options?.forceRequiresConfirmation)
            || Boolean(priorEntry?.requiresConfirmation),
          forcedRequiresConfirmation:
            Boolean(options?.forceRequiresConfirmation)
            || Boolean(priorEntry?.forcedRequiresConfirmation),
          initialPreconditionVersion:
            priorEntry?.initialPreconditionVersion ?? incomingPreconditionVersion,
          stagedExpectedVersion: conflictedDraft.expectedVersion,
          decisionToken: allocateDecisionToken(),
          editSeq: Math.max(incomingSeq, priorEntry?.editSeq ?? 0),
        }
        stagedFields.set(fieldKey, entry)
        incomingStagedFields.set(fieldKey, entry)
      }
      if (stagedFields.size === 0 && incomingStagedFields.size === 0) {
        return false
      }
      if (
        incomingStagedFields.size === 0
        && !anyExistingFieldUpdated
        && Array.from(stagedFields.values()).every((entry) => !entry.needsRefresh)
      ) {
        return false
      }

      if (isResetMount(queryClient, mountIdRef.current)) {
        return false
      }
      const supersededBeforeFetch = isSupersededSessionOwner(
        queryClient,
        conflictedDraft.sessionId,
        mountIdRef.current,
      )
      if (supersededBeforeFetch) {
        const hub = getSessionHub(queryClient, conflictedDraft.sessionId)
        if (hub && incomingStagedFields.size > 0) {
          const handoffConflict: ConflictedDraftAutosave = {
            sessionId: conflictedDraft.sessionId,
            candidateId,
            draftId: existingConflict?.draftId ?? conflictedDraft.draftId,
            expectedVersion: existingConflict?.expectedVersion ?? conflictedDraft.expectedVersion,
            fields: incomingStagedFields,
          }
          if (hub.activeListener) {
            hub.activeListener.onPredecessorDraftConflict(candidateId, handoffConflict)
          } else {
            mergeDraftConflictIntoHubPersisted(
              hub,
              conflictedDraft.sessionId,
              candidateId,
              handoffConflict,
            )
          }
        }
      } else {
        conflictedDraftsRef.current.set(candidateId, {
          sessionId: conflictedDraft.sessionId,
          candidateId,
          draftId: existingConflict?.draftId ?? conflictedDraft.draftId,
          expectedVersion: existingConflict?.expectedVersion ?? conflictedDraft.expectedVersion,
          fields: stagedFields,
        })
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
        }
      }

      try {
        const authoritativeWorkspace = await readWorkspace(conflictedDraft.sessionId)
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        if (isSupersededSessionOwner(queryClient, conflictedDraft.sessionId, mountIdRef.current)) {
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
          )
          return false
        }
        if (authoritativeWorkspace.session.session_id !== activeSessionIdRef.current) {
          return false
        }
        if (
          wouldRegressWorkspace(
            authoritativeWorkspace,
            latestWorkspaceRef.current,
            draftVersionsRef.current,
            envelopeRevisionsRef.current,
            queryClient,
          )
        ) {
          return (conflictedDraftsRef.current.get(candidateId)?.fields.size ?? 0) === 0
        }
        const authoritativeCandidate = authoritativeWorkspace.candidates.find(
          (candidate) => candidate.candidate_id === candidateId,
        )
        if (!authoritativeCandidate) {
          throw new Error('The conflicted draft candidate is no longer available.')
        }

        // Reconcile ALL candidates' conflicts and pending queues against the
        // untouched authoritative snapshot BEFORE reapplying optimistic edits.
        const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
          fromAuthoritativeFetch: true,
        })
        warningRef.current = hasAnyConflicts() ? CONFLICT_DECISION_REQUIRED_WARNING : null
        syncQueueAndConflictState()
        for (const recoveredId of recoveredCandidateIds) {
          if (recoveredId !== candidateId) {
            scheduleAutosaveRef.current?.(recoveredId)
          }
        }

        const remainingConflict = conflictedDraftsRef.current.get(candidateId)
        const candidateHasConflict = (remainingConflict?.fields.size ?? 0) > 0
        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
          setWarningTracked(hasAnyConflicts() ? CONFLICT_DECISION_REQUIRED_WARNING : null)
        } else {
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
          )
        }
        return !candidateHasConflict
      } catch {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        if (isSupersededSessionOwner(queryClient, conflictedDraft.sessionId, mountIdRef.current)) {
          const hub = getSessionHub(queryClient, conflictedDraft.sessionId)
          if (hub?.activeListener) {
            hub.activeListener.onPredecessorRefreshFailed(DRAFT_CONFLICT_REFRESH_FAILED_WARNING)
          } else if (hub?.persisted) {
            hub.persisted.warning = DRAFT_CONFLICT_REFRESH_FAILED_WARNING
          }
          return false
        }
        warningRef.current = DRAFT_CONFLICT_REFRESH_FAILED_WARNING
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          setWarningTracked(DRAFT_CONFLICT_REFRESH_FAILED_WARNING)
        }
        return false
      }
    },
    [
      commitWorkspace,
      hasAnyConflicts,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      setWarningTracked,
      syncQueueAndConflictState,
    ],
  )

  const isolateEnvelopeConflict = useCallback(
    async (
      candidateId: string,
      conflictedEnvelope: PendingEnvelopeAutosave,
      _failedFieldPath: string | null,
      options?: FlushOptions & { forceRequiresConfirmation?: boolean },
    ): Promise<boolean> => {
      const existingPending = pendingEnvelopesRef.current.get(candidateId)
      const patchesToInspect = new Map(conflictedEnvelope.fieldPatches)

      if (existingPending) {
        const remainingPending = new Map(existingPending.fieldPatches)
        for (const [fieldPath, localPatch] of patchesToInspect.entries()) {
          const newer = remainingPending.get(fieldPath)
          if (newer) {
            patchesToInspect.set(fieldPath, {
              ...newer,
              expectedRevision: localPatch.expectedRevision,
              before: localPatch.before,
            })
            remainingPending.delete(fieldPath)
          }
        }
        upsertPendingEnvelope(pendingEnvelopesRef.current, {
          ...existingPending,
          fieldPatches: remainingPending,
        })
      }

      // Immediately isolate the failed patch and any trailing patches from the
      // aborted batch while readWorkspace is in flight so nothing auto-resends.
      // Preserve any newer isolated edit (higher editSeq) rather than reverting it.
      const existingConflict = conflictedEnvelopesRef.current.get(candidateId)
      const stagedFields = new Map(existingConflict?.fields ?? [])
      const currentCandidate = latestWorkspaceRef.current.candidates.find(
        (candidate) => candidate.candidate_id === candidateId,
      )
      const incomingStagedFields = new Map<string, ConflictedEnvelopeFieldEntry>()
      let anyExistingFieldUpdated = false
      for (const patch of patchesToInspect.values()) {
        const priorEntry = stagedFields.get(patch.fieldKey)
        const incomingSeq = patch.editSeq ?? 0
        const resolvedSeq = getResolvedFieldSeq(
          queryClient,
          conflictedEnvelope.sessionId,
          candidateId,
          patch.fieldKey,
        )
        if (incomingSeq <= resolvedSeq) {
          continue
        }
        if (priorEntry && priorEntry.editSeq > incomingSeq) {
          const nextRequiresConfirmation =
            Boolean(options?.forceRequiresConfirmation) || priorEntry.requiresConfirmation
          if (nextRequiresConfirmation !== priorEntry.requiresConfirmation) {
            stagedFields.set(patch.fieldKey, {
              ...priorEntry,
              requiresConfirmation: nextRequiresConfirmation,
            })
            anyExistingFieldUpdated = true
          }
          continue
        }
        const priorRevision =
          priorEntry?.stagedExpectedRevision ?? existingConflict?.expectedRevision
        const isStalePreconditionDuplicate = Boolean(
          priorEntry
          && priorEntry.editSeq === incomingSeq
          && !priorEntry.needsRefresh
          && !options?.forceRequiresConfirmation
          && priorRevision !== undefined
          && conflictedEnvelope.envelopeId === existingConflict?.envelopeId
          && conflictedEnvelope.expectedRevision < priorRevision,
        )
        if (isStalePreconditionDuplicate && priorEntry) {
          continue
        }
        const currentField = currentCandidate
          ? findCandidateField(currentCandidate, patch.fieldKey)
          : null
        const authoritativeBefore =
          priorEntry !== undefined ? priorEntry.originalBefore : (patch.before ?? null)
        const entry: ConflictedEnvelopeFieldEntry = {
          fieldKey: patch.fieldKey,
          fieldPath: patch.fieldPath,
          patch: { ...patch, before: authoritativeBefore },
          originalBefore: authoritativeBefore,
          serverValue: priorEntry?.serverValue ?? null,
          serverSeedValue: priorEntry?.serverSeedValue ?? currentField?.seed_value ?? null,
          serverDirty: priorEntry?.serverDirty ?? false,
          serverStaleValidation: priorEntry?.serverStaleValidation ?? false,
          needsRefresh: true,
          requiresConfirmation:
            Boolean(options?.forceRequiresConfirmation)
            || Boolean(priorEntry?.requiresConfirmation),
          forcedRequiresConfirmation:
            Boolean(options?.forceRequiresConfirmation)
            || Boolean(priorEntry?.forcedRequiresConfirmation),
          initialPreconditionEnvelopeId:
            priorEntry?.initialPreconditionEnvelopeId ?? patch.envelopeId,
          initialPreconditionRevision:
            priorEntry?.initialPreconditionRevision ?? patch.expectedRevision,
          stagedExpectedRevision: conflictedEnvelope.expectedRevision,
          decisionToken: allocateDecisionToken(),
          editSeq: Math.max(incomingSeq, priorEntry?.editSeq ?? 0),
        }
        stagedFields.set(patch.fieldKey, entry)
        incomingStagedFields.set(patch.fieldKey, entry)
      }
      if (stagedFields.size === 0 && incomingStagedFields.size === 0) {
        return false
      }
      if (
        incomingStagedFields.size === 0
        && !anyExistingFieldUpdated
        && Array.from(stagedFields.values()).every((entry) => !entry.needsRefresh)
      ) {
        return false
      }

      if (isResetMount(queryClient, mountIdRef.current)) {
        return false
      }
      const supersededBeforeFetch = isSupersededSessionOwner(
        queryClient,
        conflictedEnvelope.sessionId,
        mountIdRef.current,
      )
      if (supersededBeforeFetch) {
        const hub = getSessionHub(queryClient, conflictedEnvelope.sessionId)
        if (hub && incomingStagedFields.size > 0) {
          const handoffConflict: ConflictedEnvelopeAutosave = {
            sessionId: conflictedEnvelope.sessionId,
            candidateId,
            envelopeId: existingConflict?.envelopeId ?? conflictedEnvelope.envelopeId,
            objectId: existingConflict?.objectId ?? conflictedEnvelope.objectId,
            expectedRevision: existingConflict?.expectedRevision ?? conflictedEnvelope.expectedRevision,
            fields: incomingStagedFields,
          }
          if (hub.activeListener) {
            hub.activeListener.onPredecessorEnvelopeConflict(candidateId, handoffConflict)
          } else {
            mergeEnvelopeConflictIntoHubPersisted(
              hub,
              conflictedEnvelope.sessionId,
              candidateId,
              handoffConflict,
            )
          }
        }
      } else {
        conflictedEnvelopesRef.current.set(candidateId, {
          sessionId: conflictedEnvelope.sessionId,
          candidateId,
          envelopeId: existingConflict?.envelopeId ?? conflictedEnvelope.envelopeId,
          objectId: existingConflict?.objectId ?? conflictedEnvelope.objectId,
          expectedRevision: existingConflict?.expectedRevision ?? conflictedEnvelope.expectedRevision,
          fields: stagedFields,
        })
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
        }
      }

      try {
        const authoritativeWorkspace = await readWorkspace(conflictedEnvelope.sessionId)
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        if (isSupersededSessionOwner(queryClient, conflictedEnvelope.sessionId, mountIdRef.current)) {
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
          )
          return false
        }
        if (authoritativeWorkspace.session.session_id !== activeSessionIdRef.current) {
          return false
        }
        if (
          wouldRegressWorkspace(
            authoritativeWorkspace,
            latestWorkspaceRef.current,
            draftVersionsRef.current,
            envelopeRevisionsRef.current,
            queryClient,
          )
        ) {
          return (conflictedEnvelopesRef.current.get(candidateId)?.fields.size ?? 0) === 0
        }
        const authoritativeCandidate = authoritativeWorkspace.candidates.find(
          (candidate) => candidate.candidate_id === candidateId,
        )
        const projectionRef = authoritativeCandidate?.projection_ref
        if (!authoritativeCandidate || !projectionRef) {
          throw new Error('The conflicted envelope candidate is no longer available.')
        }

        // Reconcile ALL candidates' conflicts and pending queues against the
        // untouched authoritative snapshot BEFORE reapplying optimistic edits.
        const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
          fromAuthoritativeFetch: true,
        })
        warningRef.current = hasAnyConflicts() ? CONFLICT_DECISION_REQUIRED_WARNING : null
        syncQueueAndConflictState()
        for (const recoveredId of recoveredCandidateIds) {
          if (recoveredId !== candidateId) {
            scheduleAutosaveRef.current?.(recoveredId)
          }
        }

        const remainingConflict = conflictedEnvelopesRef.current.get(candidateId)
        const candidateHasConflict = (remainingConflict?.fields.size ?? 0) > 0
        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
          setWarningTracked(hasAnyConflicts() ? CONFLICT_DECISION_REQUIRED_WARNING : null)
        } else {
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
          )
        }
        return !candidateHasConflict
      } catch {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        if (isSupersededSessionOwner(queryClient, conflictedEnvelope.sessionId, mountIdRef.current)) {
          const hub = getSessionHub(queryClient, conflictedEnvelope.sessionId)
          if (hub?.activeListener) {
            hub.activeListener.onPredecessorRefreshFailed(ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING)
          } else if (hub?.persisted) {
            hub.persisted.warning = ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING
          }
          return false
        }
        warningRef.current = ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          setWarningTracked(ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING)
        }
        return false
      }
    },
    [
      commitWorkspace,
      hasAnyConflicts,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      setWarningTracked,
      syncQueueAndConflictState,
    ],
  )

  const refreshAfterRejectedEnvelopeEdit = useCallback(
    async (
      candidateId: string,
      remainingEnvelope: PendingEnvelopeAutosave,
      options?: FlushOptions & {
        warningMessage?: string | null
        rejectedFieldRestore?: {
          fieldKey: string
          maxEditSeq?: number
          snapshot: FieldRestoreSnapshot
        }
      },
    ): Promise<void> => {
      if (isResetMount(queryClient, mountIdRef.current)) {
        return
      }
      // Immediately preserve or hand off any trailing unsent sibling patches BEFORE the GET
      // so a failed refresh or remount never drops unrelated pending edits.
      if (remainingEnvelope.fieldPatches.size > 0) {
        if (isSupersededSessionOwner(queryClient, remainingEnvelope.sessionId, mountIdRef.current)) {
          const hub = getSessionHub(queryClient, remainingEnvelope.sessionId)
          if (hub?.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
            hub.activeListener.onPredecessorPendingEnvelope(candidateId, remainingEnvelope, null)
          } else if (hub) {
            mergePendingEnvelopeIntoHubPersisted(
              hub,
              remainingEnvelope.sessionId,
              candidateId,
              remainingEnvelope,
              options?.warningMessage ?? null,
            )
          }
        } else {
          const existingPending = pendingEnvelopesRef.current.get(candidateId)
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            existingPending
              ? mergePendingEnvelopePatches(
                  remainingEnvelope,
                  Array.from(existingPending.fieldPatches.values()),
                )
              : remainingEnvelope,
          )
          syncQueueAndConflictState()
        }
      }

      const resolveAuthoritativeRestoreSnapshot = (
        authoritativeWorkspace?: CurationWorkspace,
      ): FieldRestoreSnapshot | undefined => {
        const restoreInfo = options?.rejectedFieldRestore
        if (!restoreInfo) {
          return undefined
        }
        const extracted = extractFieldRestoreSnapshot(
          authoritativeWorkspace,
          candidateId,
          restoreInfo.fieldKey,
        )
        return (
          pickFresherSnapshot(extracted, restoreInfo.snapshot, 'envelope')
          ?? extracted
          ?? restoreInfo.snapshot
        )
      }

      const restoreRejectedFieldLocally = (authoritativeWorkspace?: CurationWorkspace) => {
        const restoreInfo = options?.rejectedFieldRestore
        if (!restoreInfo || options?.updateState === false) {
          return
        }
        const { fieldKey, maxEditSeq } = restoreInfo
        const snapshot = resolveAuthoritativeRestoreSnapshot(authoritativeWorkspace)
        if (!snapshot) {
          return
        }
        const sessionId = remainingEnvelope.sessionId
        const resolvedSeq = getResolvedFieldSeq(queryClient, sessionId, candidateId, fieldKey)
        const conflictSeq =
          conflictedEnvelopesRef.current.get(candidateId)?.fields.get(fieldKey)?.editSeq ?? 0
        let pendingSeq = 0
        const pending = pendingEnvelopesRef.current.get(candidateId)
        if (pending) {
          for (const patch of pending.fieldPatches.values()) {
            if (patch.fieldKey === fieldKey && patch.editSeq !== undefined) {
              pendingSeq = Math.max(pendingSeq, patch.editSeq)
            }
          }
        }
        const supersededByNewer =
          maxEditSeq !== undefined
          && (maxEditSeq <= resolvedSeq || maxEditSeq < Math.max(pendingSeq, conflictSeq))
        if (!supersededByNewer) {
          const authoritativeCandidate = authoritativeWorkspace?.candidates.find(
            (c) => c.candidate_id === candidateId,
          )
          const incomingProj = authoritativeCandidate?.projection_ref
          const currentCand = (
            getCachedWorkspace(queryClient, sessionId) ?? latestWorkspaceRef.current
          ).candidates.find((c) => c.candidate_id === candidateId)
          const currentEnvRev =
            incomingProj
              ? Math.max(
                  envelopeRevisionsRef.current.get(incomingProj.envelope_id) ?? 0,
                  currentCand?.projection_ref?.envelope_id === incomingProj.envelope_id
                    ? currentCand.projection_ref.envelope_revision
                    : 0,
                )
              : 0
          if (authoritativeCandidate && incomingProj && incomingProj.envelope_revision >= currentEnvRev) {
            envelopeRevisionsRef.current.set(incomingProj.envelope_id, incomingProj.envelope_revision)
            if (authoritativeCandidate.draft.version !== null) {
              const prevDraftVer = draftVersionsRef.current.get(candidateId) ?? null
              draftVersionsRef.current.set(
                candidateId,
                prevDraftVer !== null
                  ? Math.max(prevDraftVer, authoritativeCandidate.draft.version)
                  : authoritativeCandidate.draft.version,
              )
            }
            const freshField = findCandidateField(authoritativeCandidate, fieldKey)
            if (freshField) {
              recordAuthoritativeFieldBaseline(
                queryClient,
                sessionId,
                candidateId,
                fieldKey,
                {
                  kind: 'envelope',
                  envelopeId: incomingProj.envelope_id,
                  revision: incomingProj.envelope_revision,
                },
                freshField.value ?? null,
                maxEditSeq ?? 0,
              )
            }
            const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(
              { ...latestWorkspaceRef.current, candidates: [authoritativeCandidate] },
              { fromAuthoritativeFetch: true, candidateIds: new Set([candidateId]) },
            )
            syncQueueAndConflictState()
            commitWorkspace((current) =>
              reapplyUnsavedChangesToWorkspace(
                mergeAuthoritativeCandidatesIntoWorkspace(
                  current,
                  { ...current, candidates: [authoritativeCandidate] },
                  new Set([candidateId]),
                ),
              ),
            )
            for (const recoveredId of recoveredCandidateIds) {
              requestAutosaveSchedule(recoveredId)
            }
            return
          }
          const resolvedSnapshot =
            selectFreshFieldRestoreSnapshot(
              snapshot,
              getCachedWorkspace(queryClient, sessionId),
              candidateId,
              fieldKey,
              'envelope',
            ) ?? snapshot
          commitWorkspace((current) =>
            reapplyUnsavedChangesToWorkspace(
              restoreFieldIfNotStale(
                current,
                candidateId,
                fieldKey,
                resolvedSnapshot,
                'envelope',
              ),
            ),
          )
        }
      }

      const notifyOrBufferRejectionAfterUnmount = (authoritativeWorkspace?: CurationWorkspace) => {
        const restoreInfo = options?.rejectedFieldRestore
        if (!restoreInfo) {
          return
        }
        const { fieldKey, maxEditSeq } = restoreInfo
        const snapshot = resolveAuthoritativeRestoreSnapshot(authoritativeWorkspace)
        const authoritativeCandidate = authoritativeWorkspace?.candidates.find(
          (c) => c.candidate_id === candidateId,
        )
        const sessionId = remainingEnvelope.sessionId
        const warningMessage =
          options?.warningMessage ?? warningRef.current ?? UNAVAILABLE_RECORD_WARNING
        if (isResetMount(queryClient, mountIdRef.current)) {
          return
        }
        const hub = getOrCreateSessionHub(queryClient, sessionId)
        if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
          hub.activeListener.onPredecessorEnvelopeFieldRejected(
            sessionId,
            candidateId,
            fieldKey,
            maxEditSeq,
            warningMessage,
            snapshot,
            authoritativeCandidate,
          )
        } else {
          bufferEnvelopeRejectionInHub(hub, {
            sessionId,
            candidateId,
            fieldKey,
            maxEditSeq,
            warningMessage,
            restoreSnapshot: snapshot,
            authoritativeCandidate,
          })
        }
      }

      try {
        const authoritativeWorkspace = await readWorkspace(remainingEnvelope.sessionId)
        if (isResetMount(queryClient, mountIdRef.current)) {
          return
        }
        if (isSupersededSessionOwner(queryClient, remainingEnvelope.sessionId, mountIdRef.current)) {
          notifyOrBufferRejectionAfterUnmount(authoritativeWorkspace)
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
            { fromRejectedRefresh: true },
          )
          return
        }
        if (authoritativeWorkspace.session.session_id !== activeSessionIdRef.current) {
          return
        }
        if (
          wouldRegressWorkspace(
            authoritativeWorkspace,
            latestWorkspaceRef.current,
            draftVersionsRef.current,
            envelopeRevisionsRef.current,
            queryClient,
          )
        ) {
          if (!mountedRef.current) {
            notifyOrBufferRejectionAfterUnmount(authoritativeWorkspace)
          } else {
            restoreRejectedFieldLocally(authoritativeWorkspace)
          }
          return
        }
        const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
          fromAuthoritativeFetch: true,
        })
        syncQueueAndConflictState()
        for (const recoveredId of recoveredCandidateIds) {
          scheduleAutosaveRef.current?.(recoveredId)
        }
        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
        } else {
          notifyOrBufferRejectionAfterUnmount(authoritativeWorkspace)
          deliverOrBufferAuthoritativeWorkspace(
            queryClient,
            authoritativeWorkspace,
            mountIdRef.current,
            { fromRejectedRefresh: true },
          )
        }
      } catch {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return
        }
        // The authoritative refresh failed after a 422/404 rejection: revert the rejected
        // field back to its known pre-edit snapshot so rejected data is never left displayed
        // as if it were saved.
        if (options?.rejectedFieldRestore) {
          const sessionId = remainingEnvelope.sessionId
          if (
            !mountedRef.current
            || isSupersededSessionOwner(queryClient, sessionId, mountIdRef.current)
          ) {
            notifyOrBufferRejectionAfterUnmount()
          } else {
            restoreRejectedFieldLocally()
          }
        }
      }
    },
    [
      commitWorkspace,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      requestAutosaveSchedule,
      syncQueueAndConflictState,
    ],
  )

  const flushPendingCandidate = useCallback(
    async (
      candidateId: string,
      options?: FlushOptions & { conflictRetriesRemaining?: number },
    ): Promise<boolean> => {
      if (isResetMount(queryClient, mountIdRef.current)) {
        return false
      }
      const pendingDraft = pendingDraftsRef.current.get(candidateId)
      if (!pendingDraft || pendingDraft.fieldChanges.size === 0) {
        return true
      }

      pendingDraftsRef.current.delete(candidateId)
      inFlightDraftsRef.current.set(candidateId, pendingDraft)
      if (scheduledCandidateIdRef.current === candidateId) {
        clearTimer()
      }

      if (options?.updateState !== false && mountedRef.current) {
        setIsSaving(true)
      }

      const filterEligiblePendingDraft = (draft: PendingDraftAutosave): PendingDraftAutosave => {
        const eligibleChanges = new Map<string, CurationDraftFieldChange>()
        const eligibleBefore = new Map<string, unknown>()
        const eligibleSeqs = new Map<string, number>()
        const eligibleVersions = new Map<string, number | null>()
        const conflictFields = conflictedDraftsRef.current.get(candidateId)?.fields
        const persistedConflictFields =
          getSessionHub(queryClient, draft.sessionId)?.persisted?.drafts.get(candidateId)?.fields
        for (const [fieldKey, change] of draft.fieldChanges.entries()) {
          const fieldSeq = draft.editSeqs?.get(fieldKey) ?? 0
          const conflictEntry = conflictFields?.get(fieldKey)
          if (conflictEntry && (fieldSeq === 0 || conflictEntry.editSeq >= fieldSeq)) {
            continue
          }
          const persistedConflictEntry = persistedConflictFields?.get(fieldKey)
          if (
            persistedConflictEntry
            && (fieldSeq === 0 || persistedConflictEntry.editSeq >= fieldSeq)
          ) {
            continue
          }
          if (
            fieldSeq > 0
            && fieldSeq <= getResolvedFieldSeq(queryClient, draft.sessionId, candidateId, fieldKey)
          ) {
            continue
          }
          eligibleChanges.set(fieldKey, change)
          if (draft.beforeValues.has(fieldKey)) {
            eligibleBefore.set(fieldKey, draft.beforeValues.get(fieldKey))
          }
          if (fieldSeq > 0) {
            eligibleSeqs.set(fieldKey, fieldSeq)
          }
          if (draft.fieldExpectedVersions?.has(fieldKey)) {
            eligibleVersions.set(fieldKey, draft.fieldExpectedVersions.get(fieldKey) ?? null)
          }
        }
        return {
          ...draft,
          fieldChanges: eligibleChanges,
          beforeValues: eligibleBefore,
          editSeqs: eligibleSeqs,
          fieldExpectedVersions: eligibleVersions,
        }
      }

      const maxAttempts = getDraftAutosaveMaxAttempts()
      const conflictRetriesRemaining =
        options?.conflictRetriesRemaining ?? Math.max(0, maxAttempts - 1)
      const expectedVersion =
        pendingDraft.expectedVersion ?? draftVersionsRef.current.get(candidateId) ?? null
      let activeDraftForRequest = filterEligiblePendingDraft(pendingDraft)
      if (activeDraftForRequest.fieldChanges.size === 0) {
        inFlightDraftsRef.current.delete(candidateId)
        if (options?.updateState !== false && mountedRef.current) {
          setIsSaving(false)
        }
        syncQueueAndConflictState()
        return !hasAnyConflicts()
      }
      // Ensure every in-flight draft request (including recursive recovery drains) has its
      // true authoritative baseline registered at the request's exact precondition and its
      // fields tracked on the parent HubInFlightOperation.
      const requestTrackedFields: HubTrackedField[] = []
      for (const fieldKey of activeDraftForRequest.fieldChanges.keys()) {
        const fieldSeq = activeDraftForRequest.editSeqs?.get(fieldKey) ?? 0
        recordAuthoritativeFieldBaseline(
          queryClient,
          activeDraftForRequest.sessionId,
          candidateId,
          fieldKey,
          { kind: 'draft', version: expectedVersion },
          activeDraftForRequest.beforeValues.get(fieldKey) ?? null,
          fieldSeq,
        )
        requestTrackedFields.push({
          candidateId,
          fieldKey,
          editSeq: fieldSeq,
        })
      }
      appendTrackedFieldsToHubOperation(
        queryClient,
        activeDraftForRequest.sessionId,
        mountIdRef.current,
        options?.trackedFields,
        requestTrackedFields,
      )
      const request = {
        session_id: activeDraftForRequest.sessionId,
        candidate_id: activeDraftForRequest.candidateId,
        draft_id: activeDraftForRequest.draftId,
        expected_version: expectedVersion,
        field_changes: Array.from(activeDraftForRequest.fieldChanges.values()),
        autosave: true,
      }

      try {
        let response: Awaited<ReturnType<typeof autosaveCurationCandidateDraft>> | undefined
        let lastTransportError: unknown = null

        for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
          if (isResetMount(queryClient, mountIdRef.current)) {
            return false
          }
          if (attempt > 1) {
            if (isSupersededSessionOwner(queryClient, pendingDraft.sessionId, mountIdRef.current)) {
              throw lastTransportError ?? new Error('Draft autosave owner superseded before retry.')
            }
            activeDraftForRequest = filterEligiblePendingDraft(activeDraftForRequest)
            if (activeDraftForRequest.fieldChanges.size === 0) {
              syncQueueAndConflictState()
              return !hasAnyConflicts()
            }
            request.field_changes = Array.from(activeDraftForRequest.fieldChanges.values())
          }
          try {
            response = await autosaveCurationCandidateDraft(request, {
              keepalive: options?.keepalive,
            })
            break
          } catch (error) {
            lastTransportError = error
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (
              isVersionConflict(error)
              || attempt === maxAttempts
              || isSupersededSessionOwner(queryClient, pendingDraft.sessionId, mountIdRef.current)
            ) {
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
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }

        const saved = response
        for (const fieldKey of activeDraftForRequest.fieldChanges.keys()) {
          clearFieldRejected(candidateId, fieldKey)
          const savedSeq = activeDraftForRequest.editSeqs?.get(fieldKey)
          if (savedSeq !== undefined) {
            markLocalFieldResolved(candidateId, fieldKey, savedSeq)
            recordResolvedFieldSeq(
              queryClient,
              activeDraftForRequest.sessionId,
              candidateId,
              fieldKey,
              savedSeq,
            )
          }
        }
        const currentTrackedVersion = draftVersionsRef.current.get(candidateId) ?? null
        const currentCandidateVersion =
          latestWorkspaceRef.current.candidates.find((c) => c.candidate_id === candidateId)
            ?.draft.version ?? null
        const cachedWorkspace = getCachedWorkspace(queryClient, pendingDraft.sessionId)
        const cachedCandidateVersion =
          cachedWorkspace?.candidates.find((c) => c.candidate_id === candidateId)?.draft.version
          ?? null
        const knownDraftVersion = [
          currentTrackedVersion,
          currentCandidateVersion,
          cachedCandidateVersion,
        ].reduce<number | null>(
          (acc, v) => (v === null ? acc : acc === null ? v : Math.max(acc, v)),
          null,
        )
        const isStaleDraftSaveResponse =
          saved.draft.version !== null
          && knownDraftVersion !== null
          && saved.draft.version < knownDraftVersion

        const existingPending = pendingDraftsRef.current.get(candidateId)
        if (existingPending) {
          // Any newer edit queued on the SAME field on top of this in-flight request
          // was authored after our own save's value; advance its baseline to the value
          // our own save just committed so reconciliation does not treat our own save
          // as a competing curator conflict.
          let updatedBefore = false
          const nextBeforeValues = new Map(existingPending.beforeValues)
          for (const savedFieldKey of activeDraftForRequest.fieldChanges.keys()) {
            if (!existingPending.fieldChanges.has(savedFieldKey)) {
              continue
            }
            const savedField = saved.draft.fields.find((f) => f.field_key === savedFieldKey)
            if (savedField) {
              nextBeforeValues.set(savedFieldKey, savedField.value ?? null)
              updatedBefore = true
            }
          }
          if (updatedBefore) {
            upsertPendingDraft(pendingDraftsRef.current, {
              ...existingPending,
              beforeValues: nextBeforeValues,
            })
          }
        }

        const committedFields: CommittedPredecessorField[] = []
        for (const savedFieldKey of activeDraftForRequest.fieldChanges.keys()) {
          const savedField = saved.draft.fields.find((f) => f.field_key === savedFieldKey)
          if (savedField) {
            committedFields.push({
              candidateId,
              fieldKey: savedFieldKey,
              committedValue: savedField.value ?? null,
              previousVersion:
                activeDraftForRequest.fieldExpectedVersions?.get(savedFieldKey)
                ?? activeDraftForRequest.expectedVersion,
              nextVersion: saved.draft.version,
              envelopeId: null,
              previousRevision: null,
              nextRevision: null,
              editSeq: activeDraftForRequest.editSeqs?.get(savedFieldKey),
            })
          }
        }
        recordCommittedFieldTransitions(queryClient, pendingDraft.sessionId, committedFields)

        if (isStaleDraftSaveResponse) {
          // A newer authoritative workspace (e.g. external v4 in state or React Query cache)
          // has already overtaken this delayed sibling response (v3). Never regress tracked
          // versions, conflict preconditions, or cached workspace fields back to v3.
          if (!hasAnyPending() && !hasAnyRejectedFields()) {
            nonConflictWarningRef.current = null
          }
          if (!hasAnyConflicts() && !hasAnyRejectedFields()) {
            warningRef.current = null
          }
          syncQueueAndConflictState()
          if (
            options?.updateState !== false
            && mountedRef.current
            && !hasAnyConflicts()
            && !hasAnyRejectedFields()
          ) {
            setWarningTracked(null)
          }
          return true
        }

        if (saved.action_log_entry) {
          recordConfirmedWorkspaceUpdate(pendingDraft.sessionId, (current) => mergeSavedDraftIntoWorkspace(current, saved))
        }

        // Reconcile any needsRefresh conflict OR stale pending sibling edits on this
        // candidate against the untouched server response BEFORE reapplying optimistic
        // edits, so neither structural cloning nor stale preconditions can silently
        // overwrite an unreviewed sibling field.
        const existingConflict = conflictedDraftsRef.current.get(candidateId)
        const hasNeedsRefresh = Boolean(
          existingConflict
          && Array.from(existingConflict.fields.values()).some((entry) => entry.needsRefresh),
        )
        const refreshedExistingPending = pendingDraftsRef.current.get(candidateId)
        const hasStalePendingSibling = Boolean(
          refreshedExistingPending && refreshedExistingPending.expectedVersion !== saved.draft.version,
        )
        let recoveredThisCandidate = false
        if (hasNeedsRefresh || hasStalePendingSibling) {
          const untouchedMerged = mergeSavedDraftIntoWorkspace(latestWorkspaceRef.current, saved)
          const reconciled = reconcileAuthoritativeWorkspace(untouchedMerged, {
            fromAuthoritativeFetch: true,
            candidateIds: new Set([candidateId]),
          })
          recoveredThisCandidate = reconciled.recoveredCandidateIds.includes(candidateId)
        } else if (existingConflict) {
          conflictedDraftsRef.current.set(candidateId, {
            ...existingConflict,
            draftId: response.draft.draft_id,
            expectedVersion: response.draft.version,
            fields: advanceDraftConflictFieldsVersion(
              existingConflict.fields,
              response.draft.version,
            ),
          })
        }

        draftVersionsRef.current.set(candidateId, response.draft.version)
        const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
        if (nextPendingDraft && nextPendingDraft.expectedVersion === response.draft.version) {
          upsertPendingDraft(pendingDraftsRef.current, {
            ...nextPendingDraft,
            draftId: response.draft.draft_id,
            expectedVersion: response.draft.version,
          })
        }
        if (!hasAnyPending() && !hasAnyRejectedFields()) {
          nonConflictWarningRef.current = null
        }
        if (!hasAnyConflicts() && !hasAnyRejectedFields()) {
          warningRef.current = null
        }
        syncQueueAndConflictState()

        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace((currentWorkspace) =>
            reapplyUnsavedChangesToWorkspace(
              mergeSavedDraftIntoWorkspace(currentWorkspace, saved),
            ),
          )
          if (!hasAnyConflicts() && !hasAnyRejectedFields()) {
            setWarningTracked(null)
          }
        } else {
          const hub = getSessionHub(queryClient, pendingDraft.sessionId)
          const baseWorkspace = hub?.pendingAuthoritativeWorkspace ?? latestWorkspaceRef.current
          const mergedWorkspace = mergeSavedDraftIntoWorkspace(baseWorkspace, saved)
          latestWorkspaceRef.current = mergedWorkspace
          deliverOrBufferAuthoritativeWorkspace(queryClient, mergedWorkspace, mountIdRef.current, {
            fromCompletedSave: true,
            committedFields,
            authoritativeCandidateIds: new Set([candidateId]),
          })
        }

        // If this save's authoritative reconciliation recovered a previously held
        // needsRefresh field on the same candidate, drain it within our bounded retry
        // budget (or schedule it and report false) so flush() never claims all work saved
        // while recovered edits sit unsaved indefinitely.
        if (recoveredThisCandidate && pendingDraftsRef.current.has(candidateId)) {
          if (
            !isSupersededSessionOwner(queryClient, pendingDraft.sessionId, mountIdRef.current)
            && conflictRetriesRemaining > 0
          ) {
            return await flushPendingCandidate(candidateId, {
              ...options,
              conflictRetriesRemaining: conflictRetriesRemaining - 1,
            })
          }
          requestAutosaveSchedule(candidateId)
          return false
        }

        return true
      } catch (error) {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        if (isVersionConflict(error)) {
          const allNonOverlapping = await isolateDraftConflict(
            candidateId,
            { ...activeDraftForRequest, expectedVersion },
            options,
          )
          // Continue saving any non-overlapping fields from the same candidate,
          // bounded by the configured attempt budget so competing updates cannot loop.
          // Never auto-retry if a remounted hook has superseded this unmounted instance.
          if (
            !isSupersededSessionOwner(queryClient, pendingDraft.sessionId, mountIdRef.current)
            && pendingDraftsRef.current.has(candidateId)
          ) {
            if (conflictRetriesRemaining > 0) {
              const nonOverlappingSaved = await flushPendingCandidate(candidateId, {
                ...options,
                conflictRetriesRemaining: conflictRetriesRemaining - 1,
              })
              return allNonOverlapping && nonOverlappingSaved
            }
            const retryCapWarning =
              'This draft keeps changing on the server. Your non-conflicted edits remain local and can be retried.'
            if (!hasAnyConflicts()) {
              warningRef.current = retryCapWarning
              if (options?.updateState !== false && mountedRef.current) {
                setWarningTracked(retryCapWarning)
              }
            }
            syncQueueAndConflictState()
          }
          return false
        }

        const eligibleAfterFailure = filterEligiblePendingDraft(activeDraftForRequest)
        if (eligibleAfterFailure.fieldChanges.size === 0) {
          syncQueueAndConflictState()
          return false
        }
        const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
        const requeuedPendingDraft = nextPendingDraft
          ? mergePendingFieldChanges(
              {
                ...eligibleAfterFailure,
                draftId: nextPendingDraft.draftId,
              },
              Array.from(nextPendingDraft.fieldChanges.values()),
              nextPendingDraft.beforeValues,
              nextPendingDraft.editSeqs,
              nextPendingDraft.fieldExpectedVersions,
            )
          : eligibleAfterFailure
        upsertPendingDraft(pendingDraftsRef.current, requeuedPendingDraft)

        const networkWarning =
          'Autosave could not reach the server. Your draft changes remain local and can be retried.'
        nonConflictWarningRef.current = networkWarning
        if (isSupersededSessionOwner(queryClient, pendingDraft.sessionId, mountIdRef.current)) {
          pendingDraftsRef.current.delete(candidateId)
          const hub = getSessionHub(queryClient, pendingDraft.sessionId)
          if (hub?.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
            hub.activeListener.onPredecessorPendingDraft(
              candidateId,
              requeuedPendingDraft,
              networkWarning,
            )
          } else if (hub) {
            mergePendingDraftIntoHubPersisted(
              hub,
              pendingDraft.sessionId,
              candidateId,
              requeuedPendingDraft,
              networkWarning,
            )
          }
          return false
        }

        warningRef.current = networkWarning
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          setWarningTracked(networkWarning)
        }

        return false
      } finally {
        inFlightDraftsRef.current.delete(candidateId)
        drainBufferedAuthoritativeWorkspaceIfIdle()
        if (options?.updateState !== false && mountedRef.current) {
          setIsSaving(false)
        }
      }
    },
    [
      clearFieldRejected,
      clearTimer,
      commitWorkspace,
      drainBufferedAuthoritativeWorkspaceIfIdle,
      hasAnyConflicts,
      hasAnyPending,
      hasAnyRejectedFields,
      isolateDraftConflict,
      markLocalFieldResolved,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      requestAutosaveSchedule,
      setWarningTracked,
      syncQueueAndConflictState,
    ],
  )

  const reconcileSavedEnvelopeNeedsRefresh = useCallback(
    (response: CurationEnvelopeFieldPatchResponse): string[] => {
      const needsCandidateReconcile = response.candidates.some((candidate) => {
        const conflict = conflictedEnvelopesRef.current.get(candidate.candidate_id)
        const hasNeedsRefresh = Boolean(
          conflict && Array.from(conflict.fields.values()).some((entry) => entry.needsRefresh),
        )
        const pending = pendingEnvelopesRef.current.get(candidate.candidate_id)
        const hasStalePending = Boolean(
          pending
          && candidate.projection_ref
          && pending.expectedRevision !== candidate.projection_ref.envelope_revision,
        )
        return hasNeedsRefresh || hasStalePending
      })
      if (!needsCandidateReconcile) {
        return []
      }
      const untouchedMerged = mergeEnvelopeFieldPatchIntoWorkspace(
        latestWorkspaceRef.current,
        response,
      )
      const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(untouchedMerged, {
        fromAuthoritativeFetch: true,
        candidateIds: new Set(response.candidates.map((candidate) => candidate.candidate_id)),
      })
      syncQueueAndConflictState()
      return recoveredCandidateIds
    },
    [reconcileAuthoritativeWorkspace, syncQueueAndConflictState],
  )

  const applySavedEnvelopePatch = useCallback((
    response: CurationEnvelopeFieldPatchResponse,
    remaining: PendingEnvelopeFieldPatch[] = [],
  ): string[] => {
    if (response.session && response.action_log_entry) {
      recordConfirmedWorkspaceUpdate(response.session.session_id, (current) => mergeEnvelopeFieldPatchIntoWorkspace(current, response))
    }
    const extraByCandidate = new Map<string, CurationDraftFieldChange[]>()
    for (const patch of remaining) {
      const existing = extraByCandidate.get(patch.candidateId) ?? []
      existing.push(...envelopePatchesToDraftFieldChanges([patch]))
      extraByCandidate.set(patch.candidateId, existing)
    }
    const recoveredCandidateIds = reconcileSavedEnvelopeNeedsRefresh(response)
    commitWorkspace((current) =>
      reapplyUnsavedChangesToWorkspace(
        mergeEnvelopeFieldPatchIntoWorkspace(current, response),
        extraByCandidate,
      ),
    )
    return recoveredCandidateIds
  }, [
    commitWorkspace,
    reapplyUnsavedChangesToWorkspace,
    reconcileSavedEnvelopeNeedsRefresh,
  ])

  const advanceEnvelopeRevisionOnConflicts = useCallback(
    (envelopeId: string, nextRevision: number) => {
      for (const [cid, conflict] of conflictedEnvelopesRef.current.entries()) {
        if (conflict.envelopeId !== envelopeId || conflict.expectedRevision >= nextRevision) {
          continue
        }
        const hasNeedsRefresh = Array.from(conflict.fields.values()).some((e) => e.needsRefresh)
        if (hasNeedsRefresh) {
          continue
        }
        const updatedFields = new Map<string, ConflictedEnvelopeFieldEntry>()
        for (const [fkey, entry] of conflict.fields.entries()) {
          const nextEntryRevision = Math.max(entry.stagedExpectedRevision, nextRevision)
          updatedFields.set(fkey, {
            ...entry,
            patch: {
              ...entry.patch,
              expectedRevision: nextEntryRevision,
            },
            stagedExpectedRevision: nextEntryRevision,
          })
        }
        conflictedEnvelopesRef.current.set(cid, {
          ...conflict,
          expectedRevision: nextRevision,
          fields: updatedFields,
        })
      }
    },
    [],
  )

  const flushPendingEnvelopeCandidate = useCallback(
    async (
      candidateId: string,
      options?: FlushOptions & { conflictRetriesRemaining?: number },
    ): Promise<boolean> => {
      if (isResetMount(queryClient, mountIdRef.current)) {
        return false
      }
      const pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
      if (!pendingEnvelope || pendingEnvelope.fieldPatches.size === 0) {
        return true
      }

      pendingEnvelopesRef.current.delete(candidateId)
      inFlightEnvelopesRef.current.set(candidateId, pendingEnvelope)
      if (scheduledCandidateIdRef.current === candidateId) {
        clearTimer()
      }

      if (options?.updateState !== false && mountedRef.current) {
        setIsSaving(true)
      }

      const isEnvelopePatchStillEligible = (patch: PendingEnvelopeFieldPatch): boolean => {
        const patchSeq = patch.editSeq ?? 0
        const conflictEntry = conflictedEnvelopesRef.current.get(candidateId)?.fields.get(patch.fieldKey)
        if (conflictEntry && (patchSeq === 0 || conflictEntry.editSeq >= patchSeq)) {
          return false
        }
        const persistedConflictEntry = getSessionHub(queryClient, pendingEnvelope.sessionId)
          ?.persisted?.envelopes.get(candidateId)?.fields.get(patch.fieldKey)
        if (
          persistedConflictEntry
          && (patchSeq === 0 || persistedConflictEntry.editSeq >= patchSeq)
        ) {
          return false
        }
        if (
          patchSeq > 0
          && patchSeq
            <= Math.max(
              getResolvedFieldSeq(
                queryClient,
                pendingEnvelope.sessionId,
                candidateId,
                patch.fieldKey,
              ),
              getRejectedPendingFieldSeq(
                queryClient,
                pendingEnvelope.sessionId,
                candidateId,
                patch.fieldKey,
              ),
            )
        ) {
          return false
        }
        return true
      }

      const maxAttempts = getDraftAutosaveMaxAttempts()
      const conflictRetriesRemaining =
        options?.conflictRetriesRemaining ?? Math.max(0, maxAttempts - 1)
      const fieldPatches = Array.from(pendingEnvelope.fieldPatches.values())
      appendTrackedFieldsToHubOperation(
        queryClient,
        pendingEnvelope.sessionId,
        mountIdRef.current,
        options?.trackedFields,
        fieldPatches.map((patch) => ({
          candidateId,
          fieldKey: patch.fieldKey,
          editSeq: patch.editSeq ?? 0,
        })),
      )
      let remainingFieldPatches = fieldPatches
      let latestRevision = pendingEnvelope.expectedRevision
      let anyPatchSucceeded = false
      let recoveredThisCandidate = false

      try {
        for (let index = 0; index < fieldPatches.length; index += 1) {
          if (isResetMount(queryClient, mountIdRef.current)) {
            return false
          }
          if (
            index > 0
            && isSupersededSessionOwner(queryClient, pendingEnvelope.sessionId, mountIdRef.current)
          ) {
            const remainingEligible = fieldPatches.slice(index).filter(isEnvelopePatchStillEligible)
            if (remainingEligible.length > 0) {
              const handoffEnvelope: PendingEnvelopeAutosave = {
                ...pendingEnvelope,
                expectedRevision: latestRevision,
                fieldPatches: new Map(
                  remainingEligible.map((patch) => [
                    patch.fieldPath,
                    anyPatchSucceeded ? { ...patch, expectedRevision: latestRevision } : patch,
                  ]),
                ),
              }
              if (isResetMount(queryClient, mountIdRef.current)) {
                return false
              }
              const hub = getSessionHub(queryClient, pendingEnvelope.sessionId)
              if (hub?.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
                hub.activeListener.onPredecessorPendingEnvelope(candidateId, handoffEnvelope, null)
              } else if (hub) {
                mergePendingEnvelopeIntoHubPersisted(
                  hub,
                  pendingEnvelope.sessionId,
                  candidateId,
                  handoffEnvelope,
                  null,
                )
              }
            }
            return false
          }
          const fieldPatch = fieldPatches[index]
          if (!fieldPatch || !isEnvelopePatchStillEligible(fieldPatch)) {
            remainingFieldPatches = fieldPatches.slice(index + 1)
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
          recordAuthoritativeFieldBaseline(
            queryClient,
            pendingEnvelope.sessionId,
            candidateId,
            fieldPatch.fieldKey,
            {
              kind: 'envelope',
              envelopeId: fieldPatch.envelopeId,
              revision: latestRevision,
            },
            fieldPatch.before ?? null,
            fieldPatch.editSeq ?? 0,
          )

          const response = await patchCurationEnvelopeField(request, {
            keepalive: options?.keepalive,
          })
          if (isResetMount(queryClient, mountIdRef.current)) {
            return false
          }
          anyPatchSucceeded = true
          clearFieldRejected(candidateId, fieldPatch.fieldKey)
          if (fieldPatch.editSeq !== undefined) {
            markLocalFieldResolved(candidateId, fieldPatch.fieldKey, fieldPatch.editSeq)
            recordResolvedFieldSeq(
              queryClient,
              pendingEnvelope.sessionId,
              candidateId,
              fieldPatch.fieldKey,
              fieldPatch.editSeq,
            )
          }
          latestRevision = response.envelope_revision
          remainingFieldPatches = fieldPatches.slice(index + 1)

          const currentTrackedRevision = envelopeRevisionsRef.current.get(response.envelope_id)
          const currentCandidateProjection = latestWorkspaceRef.current.candidates.find(
            (c) => c.candidate_id === candidateId,
          )?.projection_ref
          const currentCandidateRevision =
            currentCandidateProjection?.envelope_id === response.envelope_id
              ? currentCandidateProjection.envelope_revision
              : undefined
          const cachedWorkspace = getCachedWorkspace(queryClient, pendingEnvelope.sessionId)
          const cachedProjection = cachedWorkspace?.candidates.find(
            (c) => c.candidate_id === candidateId,
          )?.projection_ref
          const cachedCandidateRevision =
            cachedProjection?.envelope_id === response.envelope_id
              ? cachedProjection.envelope_revision
              : undefined
          const knownEnvelopeRevision = [
            currentTrackedRevision,
            currentCandidateRevision,
            cachedCandidateRevision,
          ].reduce<number | undefined>(
            (acc, v) => (v === undefined ? acc : acc === undefined ? v : Math.max(acc, v)),
            undefined,
          )
          const isStaleEnvelopeSaveResponse =
            knownEnvelopeRevision !== undefined
            && response.envelope_revision < knownEnvelopeRevision

          if (!isStaleEnvelopeSaveResponse) {
            envelopeRevisionsRef.current.set(response.envelope_id, response.envelope_revision)
            advanceEnvelopeRevisionOnConflicts(response.envelope_id, response.envelope_revision)
          }

          // Advance the baseline of any newer queued patch on the SAME field authored
          // on top of this in-flight patch so our own committed value is not treated
          // as a competing curator conflict during reconciliation.
          const queuedDuringPatch = pendingEnvelopesRef.current.get(candidateId)
          if (queuedDuringPatch) {
            const savedCandidate = response.candidates.find((c) => c.candidate_id === candidateId)
            const savedField = savedCandidate
              ? findCandidateField(savedCandidate, fieldPatch.fieldKey)
              : null
            const committedValue = savedField ? (savedField.value ?? null) : (fieldPatch.value ?? null)
            let updatedQueued = false
            const updatedQueuedPatches = new Map(queuedDuringPatch.fieldPatches)
            for (const [path, queuedPatch] of queuedDuringPatch.fieldPatches.entries()) {
              if (
                queuedPatch.fieldKey === fieldPatch.fieldKey
                && queuedPatch.envelopeId === response.envelope_id
                && queuedPatch.expectedRevision <= request.expected_revision
              ) {
                updatedQueuedPatches.set(path, {
                  ...queuedPatch,
                  before: committedValue,
                })
                updatedQueued = true
              }
            }
            if (updatedQueued) {
              upsertPendingEnvelope(pendingEnvelopesRef.current, {
                ...queuedDuringPatch,
                fieldPatches: updatedQueuedPatches,
              })
            }
          }

          const savedCandidateForTransition = response.candidates.find(
            (c) => c.candidate_id === candidateId,
          )
          const savedFieldForTransition = savedCandidateForTransition
            ? findCandidateField(savedCandidateForTransition, fieldPatch.fieldKey)
            : null
          const committedFieldValue = savedFieldForTransition
            ? (savedFieldForTransition.value ?? null)
            : (fieldPatch.value ?? null)
          const committedFieldsForPatch: CommittedPredecessorField[] = [
            {
              candidateId,
              fieldKey: fieldPatch.fieldKey,
              committedValue: committedFieldValue,
              previousVersion: null,
              nextVersion: null,
              envelopeId: response.envelope_id,
              previousRevision: request.expected_revision,
              nextRevision: response.envelope_revision,
              editSeq: fieldPatch.editSeq,
            },
          ]
          recordCommittedFieldTransitions(
            queryClient,
            pendingEnvelope.sessionId,
            committedFieldsForPatch,
          )

          if (isStaleEnvelopeSaveResponse) {
            // A newer authoritative envelope revision (in state or React Query cache) has
            // already overtaken this delayed sibling patch response. Never regress tracked
            // revisions, conflict preconditions, or cached workspace fields.
            continue
          }

          let recoveredCandidateIds: string[] = []
          if (options?.updateState !== false && mountedRef.current) {
            recoveredCandidateIds = applySavedEnvelopePatch(response, remainingFieldPatches)
          } else {
            if (response.session && response.action_log_entry) {
              recordConfirmedWorkspaceUpdate(response.session.session_id, (current) =>
                mergeEnvelopeFieldPatchIntoWorkspace(current, response),
              )
            }
            recoveredCandidateIds = reconcileSavedEnvelopeNeedsRefresh(response)
            const hub = getSessionHub(queryClient, pendingEnvelope.sessionId)
            const baseWorkspace = hub?.pendingAuthoritativeWorkspace ?? latestWorkspaceRef.current
            const mergedWorkspace = mergeEnvelopeFieldPatchIntoWorkspace(baseWorkspace, response)
            latestWorkspaceRef.current = mergedWorkspace
            deliverOrBufferAuthoritativeWorkspace(queryClient, mergedWorkspace, mountIdRef.current, {
              fromCompletedSave: true,
              committedFields: committedFieldsForPatch,
              authoritativeCandidateIds: new Set(
                response.candidates.map((candidate) => candidate.candidate_id),
              ),
            })
          }
          for (const recoveredId of recoveredCandidateIds) {
            if (recoveredId === candidateId) {
              recoveredThisCandidate = true
            } else {
              requestAutosaveSchedule(recoveredId)
            }
          }
        }

        const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        if (nextPendingEnvelope && latestRevision >= nextPendingEnvelope.expectedRevision) {
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            updatePendingEnvelopeRevision(nextPendingEnvelope, latestRevision),
          )
        }

        if (!hasAnyPending() && !hasAnyRejectedFields()) {
          nonConflictWarningRef.current = null
        }
        if (!hasAnyConflicts() && !hasAnyRejectedFields()) {
          warningRef.current = null
        }
        syncQueueAndConflictState()
        if (
          options?.updateState !== false
          && mountedRef.current
          && !hasAnyConflicts()
          && !hasAnyRejectedFields()
        ) {
          setWarningTracked(null)
        }

        // Drain any newly recovered non-overlapping envelope fields on this candidate
        // within our bounded budget (or schedule + report false) so flush() never claims
        // completion while recovered envelope edits remain pending.
        if (recoveredThisCandidate && pendingEnvelopesRef.current.has(candidateId)) {
          if (
            !isSupersededSessionOwner(queryClient, pendingEnvelope.sessionId, mountIdRef.current)
            && conflictRetriesRemaining > 0
          ) {
            return await flushPendingEnvelopeCandidate(candidateId, {
              ...options,
              conflictRetriesRemaining: conflictRetriesRemaining - 1,
            })
          }
          requestAutosaveSchedule(candidateId)
          return false
        }

        return true
      } catch (error) {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        const baseEnvelopeToRequeue: PendingEnvelopeAutosave = {
          ...pendingEnvelope,
          expectedRevision: latestRevision,
          fieldPatches: new Map(
            remainingFieldPatches.map((fieldPatch) => [fieldPatch.fieldPath, fieldPatch]),
          ),
        }
        const envelopeToRequeue = anyPatchSucceeded
          ? updatePendingEnvelopeRevision(baseEnvelopeToRequeue, latestRevision)
          : baseEnvelopeToRequeue

        if (isVersionConflict(error)) {
          const failedFieldPath = remainingFieldPatches[0]?.fieldPath ?? null
          const allNonOverlapping = await isolateEnvelopeConflict(
            candidateId,
            envelopeToRequeue,
            failedFieldPath,
            options,
          )
          // Continue saving any non-overlapping fields from the same candidate,
          // bounded by the configured attempt budget so competing revisions cannot loop.
          // Never auto-retry if a remounted hook has superseded this unmounted instance.
          if (
            !isSupersededSessionOwner(queryClient, pendingEnvelope.sessionId, mountIdRef.current)
            && pendingEnvelopesRef.current.has(candidateId)
          ) {
            if (conflictRetriesRemaining > 0) {
              const nonOverlappingSaved = await flushPendingEnvelopeCandidate(candidateId, {
                ...options,
                conflictRetriesRemaining: conflictRetriesRemaining - 1,
              })
              return allNonOverlapping && nonOverlappingSaved
            }
            const retryCapWarning =
              'This envelope keeps changing on the server. Your non-conflicted edits remain local and can be retried.'
            if (!hasAnyConflicts()) {
              warningRef.current = retryCapWarning
              if (options?.updateState !== false && mountedRef.current) {
                setWarningTracked(retryCapWarning)
              }
            }
            syncQueueAndConflictState()
          }
          return false
        }

        if (isRejectedEdit(error)) {
          const rejectedWarning =
            error.status === 404
              ? UNAVAILABLE_RECORD_WARNING
              : `This change was not saved: ${error.message}`
          nonConflictWarningRef.current = rejectedWarning
          const rejectedPatch = remainingFieldPatches[0]
          let rejectedFieldRestore:
            | { fieldKey: string; maxEditSeq?: number; snapshot: FieldRestoreSnapshot }
            | undefined
          if (rejectedPatch) {
            markFieldRejected(candidateId, rejectedPatch.fieldKey)
            const currentCandidateForRejected = latestWorkspaceRef.current.candidates.find(
              (c) => c.candidate_id === candidateId,
            )
            const currentFieldForRejected = currentCandidateForRejected
              ? findCandidateField(currentCandidateForRejected, rejectedPatch.fieldKey)
              : null
            const rejectedSeedValue = currentFieldForRejected?.seed_value ?? null
            const rejectedBeforeValue = rejectedPatch.before ?? null
            const rejectedSnapshot: FieldRestoreSnapshot = {
              value: rejectedBeforeValue,
              seedValue: rejectedSeedValue,
              dirty: !areDraftFieldValuesEqual(rejectedBeforeValue, rejectedSeedValue),
              staleValidation: false,
              envelopeId: rejectedPatch.envelopeId,
              revision: Math.max(rejectedPatch.expectedRevision, latestRevision),
            }
            rejectedFieldRestore = {
              fieldKey: rejectedPatch.fieldKey,
              maxEditSeq: rejectedPatch.editSeq,
              snapshot: rejectedSnapshot,
            }
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (rejectedPatch.editSeq !== undefined) {
              recordRejectedPendingFieldSeq(
                queryClient,
                pendingEnvelope.sessionId,
                candidateId,
                rejectedPatch.fieldKey,
                rejectedPatch.editSeq,
              )
            }
            const hub = getOrCreateSessionHub(queryClient, pendingEnvelope.sessionId)
            removeRejectedPendingEnvelopeFieldFromHubPersisted(
              hub,
              candidateId,
              rejectedPatch.fieldKey,
              rejectedPatch.editSeq,
            )
            if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
              hub.activeListener.onPredecessorEnvelopeFieldRejected(
                pendingEnvelope.sessionId,
                candidateId,
                rejectedPatch.fieldKey,
                rejectedPatch.editSeq,
                rejectedWarning,
              )
            } else if (
              !mountedRef.current
              || isSupersededSessionOwner(queryClient, pendingEnvelope.sessionId, mountIdRef.current)
            ) {
              bufferEnvelopeRejectionInHub(hub, {
                sessionId: pendingEnvelope.sessionId,
                candidateId,
                fieldKey: rejectedPatch.fieldKey,
                maxEditSeq: rejectedPatch.editSeq,
                warningMessage: rejectedWarning,
                restoreSnapshot: rejectedSnapshot,
              })
            }
          }
          await refreshAfterRejectedEnvelopeEdit(
            candidateId,
            {
              ...envelopeToRequeue,
              fieldPatches: new Map(
                remainingFieldPatches.slice(1).map((fieldPatch) => [fieldPatch.fieldPath, fieldPatch]),
              ),
            },
            { ...options, warningMessage: rejectedWarning, rejectedFieldRestore },
          )
          warningRef.current = rejectedWarning
          syncQueueAndConflictState()
          if (options?.updateState !== false && mountedRef.current) {
            setWarningTracked(rejectedWarning)
          }
          return false
        }

        const eligiblePatchesAfterFailure = remainingFieldPatches.filter(isEnvelopePatchStillEligible)
        if (eligiblePatchesAfterFailure.length === 0) {
          syncQueueAndConflictState()
          return false
        }
        const filteredEnvelopeToRequeue: PendingEnvelopeAutosave = {
          ...envelopeToRequeue,
          fieldPatches: new Map(
            eligiblePatchesAfterFailure.map((fieldPatch) => [fieldPatch.fieldPath, fieldPatch]),
          ),
        }
        const requeuedPendingEnvelope = nextPendingEnvelope
          ? mergePendingEnvelopePatches(
              filteredEnvelopeToRequeue,
              Array.from(nextPendingEnvelope.fieldPatches.values()),
            )
          : filteredEnvelopeToRequeue
        upsertPendingEnvelope(pendingEnvelopesRef.current, requeuedPendingEnvelope)

        const networkWarning =
          'Autosave could not patch the envelope field. Your edits remain local and can be retried.'
        nonConflictWarningRef.current = networkWarning
        if (isSupersededSessionOwner(queryClient, pendingEnvelope.sessionId, mountIdRef.current)) {
          pendingEnvelopesRef.current.delete(candidateId)
          const hub = getSessionHub(queryClient, pendingEnvelope.sessionId)
          if (hub?.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
            hub.activeListener.onPredecessorPendingEnvelope(
              candidateId,
              requeuedPendingEnvelope,
              networkWarning,
            )
          } else if (hub) {
            mergePendingEnvelopeIntoHubPersisted(
              hub,
              pendingEnvelope.sessionId,
              candidateId,
              requeuedPendingEnvelope,
              networkWarning,
            )
          }
          return false
        }

        warningRef.current = networkWarning
        syncQueueAndConflictState()
        if (options?.updateState !== false && mountedRef.current) {
          setWarningTracked(networkWarning)
        }

        return false
      } finally {
        inFlightEnvelopesRef.current.delete(candidateId)
        drainBufferedAuthoritativeWorkspaceIfIdle()
        if (options?.updateState !== false && mountedRef.current) {
          setIsSaving(false)
        }
      }
    },
    [
      advanceEnvelopeRevisionOnConflicts,
      applySavedEnvelopePatch,
      clearFieldRejected,
      clearTimer,
      drainBufferedAuthoritativeWorkspaceIfIdle,
      hasAnyConflicts,
      hasAnyPending,
      hasAnyRejectedFields,
      isolateEnvelopeConflict,
      markFieldRejected,
      markLocalFieldResolved,
      queryClient,
      reconcileSavedEnvelopeNeedsRefresh,
      refreshAfterRejectedEnvelopeEdit,
      requestAutosaveSchedule,
      setWarningTracked,
      syncQueueAndConflictState,
    ],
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

      const trackedFields: HubTrackedField[] = []
      const pendingDraft = pendingDraftsRef.current.get(targetCandidateId)
      if (pendingDraft) {
        for (const fieldKey of pendingDraft.fieldChanges.keys()) {
          trackedFields.push({
            candidateId: targetCandidateId,
            fieldKey,
            editSeq: pendingDraft.editSeqs?.get(fieldKey) ?? 0,
          })
        }
      }
      const pendingEnvelope = pendingEnvelopesRef.current.get(targetCandidateId)
      if (pendingEnvelope) {
        for (const patch of pendingEnvelope.fieldPatches.values()) {
          trackedFields.push({
            candidateId: targetCandidateId,
            fieldKey: patch.fieldKey,
            editSeq: patch.editSeq ?? 0,
          })
        }
      }

      const runOptions: FlushOptions | undefined =
        trackedFields.length > 0 ? { ...options, trackedFields } : options
      const nextSave = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        const draftSaved = await flushPendingCandidate(targetCandidateId, runOptions)
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        const envelopeSaved = await flushPendingEnvelopeCandidate(targetCandidateId, runOptions)
        const targetHasConflicts =
          (conflictedDraftsRef.current.get(targetCandidateId)?.fields.size ?? 0) > 0
          || (conflictedEnvelopesRef.current.get(targetCandidateId)?.fields.size ?? 0) > 0
        return draftSaved && envelopeSaved && !targetHasConflicts
      })
      trackSave(nextSave, trackedFields.length > 0 ? trackedFields : undefined)
      return nextSave
    },
    [activeCandidateId, flushPendingCandidate, flushPendingEnvelopeCandidate, queryClient, trackSave],
  )

  const flushAllPendingChanges = useCallback(
    async (options?: FlushOptions): Promise<boolean> => {
      clearTimer()

      // Track candidates already attempted in this flush pass so failing edits remain
      // bounded to one pass while newly recovered candidates (e.g. from another
      // candidate's 409 authoritative refresh or a settling predecessor operation) are
      // also flushed instead of stranded.
      const flushedCandidateIds = new Set<string>()
      const collectUnflushedCandidateIds = () =>
        Array.from(
          new Set([
            ...pendingDraftsRef.current.keys(),
            ...pendingEnvelopesRef.current.keys(),
          ]),
        ).filter((cid) => !flushedCandidateIds.has(cid))

      let allSucceeded = true
      const awaitedLocalOps = new Set<Promise<boolean>>()
      const isLocalOpStillUnresolved = (op: {
        promise: Promise<boolean>
        fields?: HubTrackedField[]
      }): boolean => {
        if (!op.fields || op.fields.length === 0) {
          return true
        }
        return op.fields.some((field) => {
          if (field.editSeq === 0) {
            return true
          }
          const key = resolvedFieldKey(field.candidateId, field.fieldKey)
          const localResolved = localResolvedFieldSeqsRef.current.get(key) ?? 0
          const hubResolved = getResolvedFieldSeq(
            queryClient,
            activeSessionIdRef.current,
            field.candidateId,
            field.fieldKey,
          )
          return field.editSeq > Math.max(localResolved, hubResolved)
        })
      }
      const awaitedPredecessorOps = new Set<Promise<boolean>>()
      // Snapshot relevant predecessor operations active when flush() starts so
      // operations that settle DURING our local sibling save (handing off edits or
      // rejecting with 422 and removing themselves from hub.inFlightOperations) are
      // still accounted for before flush() returns.
      const observedPredecessorOps = new Set<HubInFlightOperation>()
      const collectRelevantPredecessorOps = (hub: SessionAutosaveHub | null) => {
        if (!hub) {
          return
        }
        for (const op of hub.inFlightOperations) {
          if (op.mountId < mountIdRef.current && isHubOperationRelevant(hub, op)) {
            observedPredecessorOps.add(op)
          }
        }
      }
      if (
        isResetMount(queryClient, mountIdRef.current)
      ) {
        return false
      }
      if (
        queryClient
        && !isSupersededSessionOwner(queryClient, activeSessionIdRef.current, mountIdRef.current)
      ) {
        collectRelevantPredecessorOps(getSessionHub(queryClient, activeSessionIdRef.current))
      }
      let keepFlushing = true

      while (keepFlushing) {
        // Wait for EVERY currently queued local operation (not just the tail of
        // saveSequenceRef) so a succeeding chained sibling save can never mask an
        // earlier in-flight 422 rejection while transient failures recovered by a
        // later chained save still resolve cleanly.
        const collectPendingLocalOps = () =>
          Array.from(localInFlightOpsRef.current).filter(
            (op) => !awaitedLocalOps.has(op.promise),
          )
        let pendingLocalOps = collectPendingLocalOps()
        while (pendingLocalOps.length > 0) {
          for (const op of pendingLocalOps) {
            awaitedLocalOps.add(op.promise)
          }
          const localResults = await Promise.all(pendingLocalOps.map((op) => op.promise))
          const hasUnresolvedLocalFailure = pendingLocalOps.some(
            (op, idx) => !localResults[idx] && isLocalOpStillUnresolved(op),
          )
          if (
            hasUnresolvedLocalFailure
            && (hasAnyRejectedFields() || collectUnflushedCandidateIds().length === 0)
          ) {
            allSucceeded = false
          }
          pendingLocalOps = collectPendingLocalOps()
        }
        while (saveSequenceRef.current) {
          const pending = saveSequenceRef.current
          const inFlightSucceeded = await pending
          if (
            !inFlightSucceeded
            && !awaitedLocalOps.has(pending)
            && (hasAnyRejectedFields() || collectUnflushedCandidateIds().length === 0)
          ) {
            allSucceeded = false
          }
          if (saveSequenceRef.current === pending) {
            break
          }
        }

        let nextCandidateIds = collectUnflushedCandidateIds()
        while (nextCandidateIds.length > 0) {
          if (
            isResetMount(queryClient, mountIdRef.current)
            || isSupersededSessionOwner(queryClient, activeSessionIdRef.current, mountIdRef.current)
          ) {
            break
          }
          for (const candidateId of nextCandidateIds) {
            if (
              isResetMount(queryClient, mountIdRef.current)
              || isSupersededSessionOwner(queryClient, activeSessionIdRef.current, mountIdRef.current)
            ) {
              break
            }
            flushedCandidateIds.add(candidateId)
            const candidateSaved = await flushPendingChanges(candidateId, options)
            allSucceeded = candidateSaved && allSucceeded
          }
          nextCandidateIds = collectUnflushedCandidateIds()
        }

        if (!allSucceeded || hasAnyConflicts()) {
          keepFlushing = false
          break
        }
        if (
          isResetMount(queryClient, mountIdRef.current)
          || isSupersededSessionOwner(queryClient, activeSessionIdRef.current, mountIdRef.current)
        ) {
          keepFlushing = false
          break
        }
        // Before returning true, wait for any strictly older predecessor mount operations
        // observed at start or still in flight so a remounted editor never lets
        // Submit/Accept/Revalidate pass while a predecessor's PATCH/409/422 is unsettled
        // or settled mid-save with a handoff/rejection (strict mountId order prevents deadlocks).
        const hub = getSessionHub(queryClient, activeSessionIdRef.current)
        collectRelevantPredecessorOps(hub)
        const predecessorOps = hub
          ? Array.from(observedPredecessorOps).filter(
              (op) =>
                op.mountId < mountIdRef.current
                && isHubOperationRelevant(hub, op)
                && !awaitedPredecessorOps.has(op.promise),
            )
          : []
        if (predecessorOps.length === 0) {
          keepFlushing = false
          break
        }
        for (const op of predecessorOps) {
          awaitedPredecessorOps.add(op.promise)
        }
        const predecessorResults = await Promise.all(predecessorOps.map((op) => op.promise))
        // Allow newly handed-off or recovered edits on previously succeeded candidates to
        // be flushed in the next pass (strictly bounded because any failed pass breaks
        // immediately and each predecessor op is awaited at most once).
        flushedCandidateIds.clear()
        const newlyQueuedAfterPredecessor = collectUnflushedCandidateIds().length > 0
        if (hub) {
          for (let i = 0; i < predecessorOps.length; i += 1) {
            const op = predecessorOps[i]
            const opSucceeded = predecessorResults[i]
            if (opSucceeded || !isHubOperationRelevant(hub, op)) {
              continue
            }
            // A relevant predecessor op that ended in a field rejection (e.g. 422) or
            // failed without handing off retryable pending work must prevent flush() from
            // reporting success (while still letting Pass 2 flush any clean trailing handoffs).
            if (hasRejectedHubOperationField(hub, op) || !newlyQueuedAfterPredecessor) {
              allSucceeded = false
            }
          }
        }
      }

      return (
        !isResetMount(queryClient, mountIdRef.current)
        && allSucceeded
        && !hasAnyConflicts()
      )
    },
    [clearTimer, flushPendingChanges, hasAnyConflicts, hasAnyRejectedFields, queryClient],
  )

  const refreshFieldConflict = useCallback(
    async (
      candidateId: string,
      fieldKey: string,
      override?: CurationDraftFieldChange,
    ): Promise<boolean> => {
      const snapshotDraftEntry = conflictedDraftsRef.current.get(candidateId)?.fields.get(fieldKey)
      const snapshotEnvelopeEntry =
        conflictedEnvelopesRef.current.get(candidateId)?.fields.get(fieldKey)
      const reviewedDraftEditSeq = snapshotDraftEntry?.editSeq
      const reviewedEnvelopeEditSeq = snapshotEnvelopeEntry?.editSeq

      const runRefresh = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        const draftConflict = conflictedDraftsRef.current.get(candidateId)
        const draftEntry = draftConflict?.fields.get(fieldKey)
        if (draftConflict && draftEntry) {
          if (reviewedDraftEditSeq !== undefined && draftEntry.editSeq > reviewedDraftEditSeq) {
            return false
          }
          const nextChange = override ? { ...override, field_key: fieldKey } : draftEntry.change
          if (override) {
            const overrideSeq = allocateEditSeq()
            const updatedFields = new Map(draftConflict.fields)
            updatedFields.set(fieldKey, {
              ...draftEntry,
              change: nextChange,
              editSeq: overrideSeq,
            })
            conflictedDraftsRef.current.set(candidateId, {
              ...draftConflict,
              fields: updatedFields,
            })
            syncQueueAndConflictState()
            if (mountedRef.current) {
              commitWorkspace((current) =>
                applyDraftFieldChangesToWorkspace(current, candidateId, [nextChange]),
              )
            }
          }

          if (mountedRef.current) {
            setIsSaving(true)
          }
          try {
            const authoritativeWorkspace = await readWorkspace(draftConflict.sessionId)
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)) {
              deliverOrBufferAuthoritativeWorkspace(
                queryClient,
                authoritativeWorkspace,
                mountIdRef.current,
              )
              return false
            }
            if (authoritativeWorkspace.session.session_id !== activeSessionIdRef.current) {
              return false
            }
            if (
              !wouldRegressWorkspace(
                authoritativeWorkspace,
                latestWorkspaceRef.current,
                draftVersionsRef.current,
                envelopeRevisionsRef.current,
                queryClient,
              )
            ) {
              const authoritativeCandidate = authoritativeWorkspace.candidates.find(
                (candidate) => candidate.candidate_id === candidateId,
              )
              if (!authoritativeCandidate) {
                throw new Error('The conflicted draft candidate is no longer available.')
              }
              const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(
                authoritativeWorkspace,
                { fromAuthoritativeFetch: true },
              )
              if (hasAnyConflicts()) {
                warningRef.current = CONFLICT_DECISION_REQUIRED_WARNING
              } else if (!hasAnyPending() && !hasAnyRejectedFields()) {
                nonConflictWarningRef.current = null
                warningRef.current = null
              } else if (warningRef.current && CONFLICT_ONLY_WARNINGS.has(warningRef.current)) {
                warningRef.current = nonConflictWarningRef.current
              }
              syncQueueAndConflictState()
              for (const recoveredId of recoveredCandidateIds) {
                if (recoveredId !== candidateId) {
                  scheduleAutosaveRef.current?.(recoveredId)
                }
              }
              if (mountedRef.current) {
                commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
                syncWarningAfterResolution()
              } else {
                deliverOrBufferAuthoritativeWorkspace(
                  queryClient,
                  authoritativeWorkspace,
                  mountIdRef.current,
                )
              }
            }
          } catch {
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)) {
              const hub = getSessionHub(queryClient, draftConflict.sessionId)
              if (hub?.activeListener) {
                hub.activeListener.onPredecessorRefreshFailed(DRAFT_CONFLICT_REFRESH_FAILED_WARNING)
              } else if (hub?.persisted) {
                hub.persisted.warning = DRAFT_CONFLICT_REFRESH_FAILED_WARNING
              }
              return false
            }
            warningRef.current = DRAFT_CONFLICT_REFRESH_FAILED_WARNING
            syncQueueAndConflictState()
            if (mountedRef.current) {
              setWarningTracked(DRAFT_CONFLICT_REFRESH_FAILED_WARNING)
            }
            return false
          } finally {
            if (mountedRef.current) {
              setIsSaving(false)
            }
          }

          // Flush any non-overlapping sibling fields that proved unchanged on
          // the server, while NEVER writing any field still requiring confirmation.
          const fieldStillConflicted = Boolean(
            conflictedDraftsRef.current.get(candidateId)?.fields.has(fieldKey),
          )
          if (
            !isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)
            && pendingDraftsRef.current.has(candidateId)
          ) {
            const nonOverlappingSaved = await flushPendingCandidate(candidateId)
            return !fieldStillConflicted && nonOverlappingSaved
          }
          return !fieldStillConflicted
        }

        const envelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
        const envelopeEntry = envelopeConflict?.fields.get(fieldKey)
        if (envelopeConflict && envelopeEntry) {
          if (
            reviewedEnvelopeEditSeq !== undefined
            && envelopeEntry.editSeq > reviewedEnvelopeEditSeq
          ) {
            return false
          }
          const currentCandidate = latestWorkspaceRef.current.candidates.find(
            (candidate) => candidate.candidate_id === candidateId,
          )
          const currentField = currentCandidate
            ? findCandidateField(currentCandidate, fieldKey)
            : null
          const fallbackSeed = currentField?.seed_value ?? envelopeEntry.serverSeedValue
          const nextValue = override
            ? resolveChangeLocalValue(override, fallbackSeed)
            : envelopeEntry.patch.value
          const overrideSeq = override ? allocateEditSeq() : envelopeEntry.editSeq
          const nextPatch: PendingEnvelopeFieldPatch = {
            ...envelopeEntry.patch,
            value: nextValue,
            editSeq: overrideSeq,
            ...(override?.confirm_unresolved !== undefined
              ? { confirmUnresolved: override.confirm_unresolved }
              : {}),
          }
          if (override) {
            const updatedFields = new Map(envelopeConflict.fields)
            updatedFields.set(fieldKey, {
              ...envelopeEntry,
              patch: nextPatch,
              editSeq: overrideSeq,
            })
            conflictedEnvelopesRef.current.set(candidateId, {
              ...envelopeConflict,
              fields: updatedFields,
            })
            syncQueueAndConflictState()
            if (mountedRef.current) {
              commitWorkspace((current) =>
                applyDraftFieldChangesToWorkspace(
                  current,
                  candidateId,
                  envelopePatchesToDraftFieldChanges([nextPatch]),
                ),
              )
            }
          }

          if (mountedRef.current) {
            setIsSaving(true)
          }
          try {
            const authoritativeWorkspace = await readWorkspace(envelopeConflict.sessionId)
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)) {
              deliverOrBufferAuthoritativeWorkspace(
                queryClient,
                authoritativeWorkspace,
                mountIdRef.current,
              )
              return false
            }
            if (authoritativeWorkspace.session.session_id !== activeSessionIdRef.current) {
              return false
            }
            if (
              !wouldRegressWorkspace(
                authoritativeWorkspace,
                latestWorkspaceRef.current,
                draftVersionsRef.current,
                envelopeRevisionsRef.current,
                queryClient,
              )
            ) {
              const authoritativeCandidate = authoritativeWorkspace.candidates.find(
                (candidate) => candidate.candidate_id === candidateId,
              )
              if (!authoritativeCandidate?.projection_ref) {
                throw new Error('The conflicted envelope candidate is no longer available.')
              }
              const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(
                authoritativeWorkspace,
                { fromAuthoritativeFetch: true },
              )
              if (hasAnyConflicts()) {
                warningRef.current = CONFLICT_DECISION_REQUIRED_WARNING
              } else if (!hasAnyPending() && !hasAnyRejectedFields()) {
                nonConflictWarningRef.current = null
                warningRef.current = null
              } else if (warningRef.current && CONFLICT_ONLY_WARNINGS.has(warningRef.current)) {
                warningRef.current = nonConflictWarningRef.current
              }
              syncQueueAndConflictState()
              for (const recoveredId of recoveredCandidateIds) {
                if (recoveredId !== candidateId) {
                  scheduleAutosaveRef.current?.(recoveredId)
                }
              }
              if (mountedRef.current) {
                commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
                syncWarningAfterResolution()
              } else {
                deliverOrBufferAuthoritativeWorkspace(
                  queryClient,
                  authoritativeWorkspace,
                  mountIdRef.current,
                )
              }
            }
          } catch {
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)) {
              const hub = getSessionHub(queryClient, envelopeConflict.sessionId)
              if (hub?.activeListener) {
                hub.activeListener.onPredecessorRefreshFailed(
                  ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING,
                )
              } else if (hub?.persisted) {
                hub.persisted.warning = ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING
              }
              return false
            }
            warningRef.current = ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING
            syncQueueAndConflictState()
            if (mountedRef.current) {
              setWarningTracked(ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING)
            }
            return false
          } finally {
            if (mountedRef.current) {
              setIsSaving(false)
            }
          }

          const fieldStillConflicted = Boolean(
            conflictedEnvelopesRef.current.get(candidateId)?.fields.has(fieldKey),
          )
          if (
            !isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)
            && pendingEnvelopesRef.current.has(candidateId)
          ) {
            const nonOverlappingSaved = await flushPendingEnvelopeCandidate(candidateId)
            return !fieldStillConflicted && nonOverlappingSaved
          }
          return !fieldStillConflicted
        }

        return true
      })
      trackSave(runRefresh)
      return runRefresh
    },
    [
      commitWorkspace,
      flushPendingCandidate,
      flushPendingEnvelopeCandidate,
      hasAnyConflicts,
      hasAnyPending,
      hasAnyRejectedFields,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      setWarningTracked,
      syncQueueAndConflictState,
      syncWarningAfterResolution,
      trackSave,
    ],
  )

  const confirmFieldConflict = useCallback(
    async (
      candidateId: string,
      fieldKey: string,
      override?: CurationDraftFieldChange,
    ): Promise<boolean> => {
      // Capture the exact conflict state the curator reviewed at click time so a
      // queued retry-refresh or background update can never silently turn into an overwrite.
      const snapshotDraftConflict = conflictedDraftsRef.current.get(candidateId)
      const snapshotDraftEntry = snapshotDraftConflict?.fields.get(fieldKey)
      const snapshotEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
      const snapshotEnvelopeEntry = snapshotEnvelopeConflict?.fields.get(fieldKey)
      if (snapshotDraftEntry?.needsRefresh || snapshotEnvelopeEntry?.needsRefresh) {
        return refreshFieldConflict(candidateId, fieldKey, override)
      }
      const reviewedDraftServerValue = snapshotDraftEntry?.serverValue
      const reviewedDraftDecisionToken = snapshotDraftEntry?.decisionToken
      const reviewedDraftEditSeq = snapshotDraftEntry?.editSeq
      const reviewedEnvelopeServerValue = snapshotEnvelopeEntry?.serverValue
      const reviewedEnvelopeDecisionToken = snapshotEnvelopeEntry?.decisionToken
      const reviewedEnvelopeEditSeq = snapshotEnvelopeEntry?.editSeq

      // Once the curator explicitly initiates Keep, mark the conflict ineligible for
      // subsequent automatic own-save recovery even while in flight or after 422/network failure.
      if (snapshotDraftConflict && snapshotDraftEntry && !snapshotDraftEntry.forcedRequiresConfirmation) {
        const markedFields = new Map(snapshotDraftConflict.fields)
        markedFields.set(fieldKey, { ...snapshotDraftEntry, forcedRequiresConfirmation: true })
        conflictedDraftsRef.current.set(candidateId, {
          ...snapshotDraftConflict,
          fields: markedFields,
        })
      }
      if (
        snapshotEnvelopeConflict
        && snapshotEnvelopeEntry
        && !snapshotEnvelopeEntry.forcedRequiresConfirmation
      ) {
        const markedFields = new Map(snapshotEnvelopeConflict.fields)
        markedFields.set(fieldKey, { ...snapshotEnvelopeEntry, forcedRequiresConfirmation: true })
        conflictedEnvelopesRef.current.set(candidateId, {
          ...snapshotEnvelopeConflict,
          fields: markedFields,
        })
      }

      const runConfirm = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        const draftConflict = conflictedDraftsRef.current.get(candidateId)
        const draftEntry = draftConflict?.fields.get(fieldKey)
        if (draftConflict && draftEntry) {
          if (
            draftEntry.needsRefresh
            || (
              snapshotDraftEntry
              && (
                draftEntry.decisionToken !== reviewedDraftDecisionToken
                || draftEntry.editSeq !== reviewedDraftEditSeq
                || !areDraftFieldValuesEqual(draftEntry.serverValue, reviewedDraftServerValue)
              )
            )
          ) {
            return false
          }

          const nextEditSeq = override ? allocateEditSeq() : draftEntry.editSeq
          const nextChange = override ? { ...override, field_key: fieldKey } : draftEntry.change
          if (override || !draftEntry.forcedRequiresConfirmation) {
            const updatedFields = new Map(draftConflict.fields)
            updatedFields.set(fieldKey, {
              ...draftEntry,
              change: nextChange,
              editSeq: nextEditSeq,
              forcedRequiresConfirmation: true,
            })
            conflictedDraftsRef.current.set(candidateId, {
              ...draftConflict,
              fields: updatedFields,
            })
            syncQueueAndConflictState()
            if (override && mountedRef.current) {
              commitWorkspace((current) =>
                applyDraftFieldChangesToWorkspace(current, candidateId, [nextChange]),
              )
            }
          }

          if (mountedRef.current) {
            setIsSaving(true)
          }
          const expectedVersion = draftConflict.expectedVersion
          try {
            const response = await autosaveCurationCandidateDraft({
              session_id: draftConflict.sessionId,
              candidate_id: candidateId,
              draft_id: draftConflict.draftId,
              expected_version: expectedVersion,
              field_changes: [nextChange],
              autosave: true,
            })

            if (
              draftConflict.sessionId !== activeSessionIdRef.current
              || isResetMount(queryClient, mountIdRef.current)
            ) {
              return false
            }
            recordResolvedFieldSeq(
              queryClient,
              draftConflict.sessionId,
              candidateId,
              fieldKey,
              nextEditSeq,
            )
            if (
              !mountedRef.current
              || isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)
            ) {
              const hub = getOrCreateSessionHub(queryClient, draftConflict.sessionId)
              const resolution: PredecessorFieldResolution = {
                sessionId: draftConflict.sessionId,
                candidateId,
                fieldKey,
                persistenceKind: 'draft',
                resolvedEditSeq: nextEditSeq,
                draftResponse: response,
              }
              if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
                hub.activeListener.onPredecessorFieldResolved(resolution)
              } else {
                const removed = removeResolvedFieldFromHubPersisted(
                  hub,
                  candidateId,
                  fieldKey,
                  'draft',
                  nextEditSeq,
                )
                const fallbackConflict = conflictedDraftsRef.current.get(candidateId) ?? draftConflict
                const fallbackEntry = fallbackConflict.fields.get(fieldKey) ?? draftEntry
                const localSnapshot: FieldRestoreSnapshot | null = !fallbackEntry.needsRefresh
                  ? {
                      value: fallbackEntry.serverValue,
                      seedValue: fallbackEntry.serverSeedValue,
                      dirty: fallbackEntry.serverDirty,
                      staleValidation: fallbackEntry.serverStaleValidation,
                      version: fallbackEntry.stagedExpectedVersion ?? fallbackConflict.expectedVersion,
                    }
                  : null
                const fallbackSnapshot = pickFresherSnapshot(
                  removed.serverSnapshot,
                  localSnapshot,
                  'draft',
                )
                if (fallbackSnapshot) {
                  resolution.staleRestoreSnapshot = fallbackSnapshot
                }
                hub.pendingResolutions.push(resolution)
              }
              return true
            }
            clearFieldRejected(candidateId, fieldKey)
            const currentTrackedVersion = draftVersionsRef.current.get(candidateId) ?? null
            const currentCandidateVersion =
              latestWorkspaceRef.current.candidates.find((c) => c.candidate_id === candidateId)
                ?.draft.version ?? null
            const cachedWorkspace = getCachedWorkspace(queryClient, draftConflict.sessionId)
            const cachedCandidateVersion =
              cachedWorkspace?.candidates.find((c) => c.candidate_id === candidateId)?.draft.version
              ?? null
            const knownDraftVersion = [
              currentTrackedVersion,
              currentCandidateVersion,
              cachedCandidateVersion,
            ].reduce<number | null>(
              (acc, v) => (v === null ? acc : acc === null ? v : Math.max(acc, v)),
              null,
            )
            const isStaleConfirmResponse =
              response.draft.version !== null
              && knownDraftVersion !== null
              && response.draft.version < knownDraftVersion

            if (isStaleConfirmResponse) {
              // Workspace already advanced past this delayed Keep response (e.g. another
              // curator wrote v4 after our Keep created v3). Never regress tracked versions
              // or leave the obsolete Keep value displayed as saved: restore the newer
              // authoritative field snapshot unless the curator queued a genuinely newer edit.
              const latestDraftConflict = conflictedDraftsRef.current.get(candidateId)
              const currentEntry = latestDraftConflict?.fields.get(fieldKey)
              const hasNewerLocalEdit = Boolean(currentEntry && currentEntry.editSeq > nextEditSeq)
              if (!hasNewerLocalEdit && latestDraftConflict) {
                const remainingFields = new Map(latestDraftConflict.fields)
                remainingFields.delete(fieldKey)
                if (remainingFields.size === 0) {
                  conflictedDraftsRef.current.delete(candidateId)
                } else {
                  conflictedDraftsRef.current.set(candidateId, {
                    ...latestDraftConflict,
                    fields: remainingFields,
                  })
                }
              }
              syncQueueAndConflictState()
              if (mountedRef.current) {
                if (!hasNewerLocalEdit) {
                  const restoreSource = currentEntry ?? draftEntry
                  const baseSnapshot: FieldRestoreSnapshot = {
                    value: restoreSource.serverValue,
                    seedValue: restoreSource.serverSeedValue,
                    dirty: restoreSource.serverDirty,
                    staleValidation: restoreSource.serverStaleValidation,
                    version:
                      restoreSource.stagedExpectedVersion
                      ?? latestDraftConflict?.expectedVersion
                      ?? draftConflict.expectedVersion,
                  }
                  const restoreSnapshot =
                    selectFreshFieldRestoreSnapshot(
                      baseSnapshot,
                      cachedWorkspace,
                      candidateId,
                      fieldKey,
                      'draft',
                    ) ?? baseSnapshot
                  commitWorkspace((currentWorkspace) =>
                    reapplyUnsavedChangesToWorkspace(
                      restoreFieldIfNotStale(
                        currentWorkspace,
                        candidateId,
                        fieldKey,
                        restoreSnapshot,
                        'draft',
                      ),
                    ),
                  )
                }
                syncWarningAfterResolution()
              }
              return true
            }

            if (response.action_log_entry) {
              recordConfirmedWorkspaceUpdate(draftConflict.sessionId, (current) =>
                mergeSavedDraftIntoWorkspace(current, response),
              )
            }
            draftVersionsRef.current.set(candidateId, response.draft.version)

            let remainingNeedsRefresh = false
            let newerQueuedWhileConfirmInFlight: ConflictedDraftFieldEntry | null = null
            const latestDraftConflict = conflictedDraftsRef.current.get(candidateId)
            if (latestDraftConflict) {
              const currentEntry = latestDraftConflict.fields.get(fieldKey)
              if (currentEntry && currentEntry.editSeq > nextEditSeq) {
                newerQueuedWhileConfirmInFlight = currentEntry
              }
              const remainingFields = new Map(latestDraftConflict.fields)
              remainingFields.delete(fieldKey)
              if (remainingFields.size === 0) {
                conflictedDraftsRef.current.delete(candidateId)
              } else {
                remainingNeedsRefresh = Array.from(remainingFields.values()).some(
                  (entry) => entry.needsRefresh,
                )
                conflictedDraftsRef.current.set(candidateId, {
                  ...latestDraftConflict,
                  draftId: remainingNeedsRefresh
                    ? latestDraftConflict.draftId
                    : response.draft.draft_id,
                  expectedVersion: remainingNeedsRefresh
                    ? latestDraftConflict.expectedVersion
                    : response.draft.version,
                  fields: remainingNeedsRefresh
                    ? remainingFields
                    : advanceDraftConflictFieldsVersion(remainingFields, response.draft.version),
                })
              }
            }

            // Reconcile any remaining needsRefresh conflicts OR stale pending sibling edits
            // on this candidate against the untouched authoritative response BEFORE advancing
            // versions, so an unreviewed sibling edit at an older version never silently
            // overwrites another curator's change.
            const pendingBeforeReconcile = pendingDraftsRef.current.get(candidateId)
            const hasStalePendingSibling = Boolean(
              pendingBeforeReconcile && pendingBeforeReconcile.expectedVersion !== response.draft.version,
            )
            if (remainingNeedsRefresh || hasStalePendingSibling) {
              const untouchedMerged = mergeSavedDraftIntoWorkspace(
                latestWorkspaceRef.current,
                response,
              )
              reconcileAuthoritativeWorkspace(untouchedMerged, {
                fromAuthoritativeFetch: true,
                candidateIds: new Set([candidateId]),
              })
            }

            const nextPendingDraft = pendingDraftsRef.current.get(candidateId)
            if (nextPendingDraft && nextPendingDraft.expectedVersion === response.draft.version) {
              upsertPendingDraft(pendingDraftsRef.current, {
                ...nextPendingDraft,
                draftId: response.draft.draft_id,
                expectedVersion: response.draft.version,
              })
            }
            if (newerQueuedWhileConfirmInFlight) {
              const confirmedField = findCandidateField(response.candidate, fieldKey)
              const confirmedServerValue =
                confirmedField?.value
                ?? resolveChangeLocalValue(nextChange, newerQueuedWhileConfirmInFlight.serverSeedValue)
              const currentPending = pendingDraftsRef.current.get(candidateId) ?? {
                sessionId: draftConflict.sessionId,
                candidateId,
                draftId: response.draft.draft_id,
                expectedVersion: response.draft.version,
                fieldChanges: new Map<string, CurationDraftFieldChange>(),
                beforeValues: new Map<string, unknown>(),
                editSeqs: new Map<string, number>(),
              }
              upsertPendingDraft(
                pendingDraftsRef.current,
                mergePendingFieldChanges(
                  currentPending,
                  [newerQueuedWhileConfirmInFlight.change],
                  new Map([[fieldKey, confirmedServerValue]]),
                  new Map([[fieldKey, newerQueuedWhileConfirmInFlight.editSeq]]),
                ),
              )
              scheduleAutosaveRef.current?.(candidateId)
            }

            syncQueueAndConflictState()
            if (mountedRef.current) {
              commitWorkspace((currentWorkspace) =>
                reapplyUnsavedChangesToWorkspace(
                  mergeSavedDraftIntoWorkspace(currentWorkspace, response),
                ),
              )
              syncWarningAfterResolution()
            }
            return true
          } catch (error) {
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isVersionConflict(error)) {
              // Repeated conflict: preserve requiresConfirmation=true and require a fresh decision,
              // while NEVER overwriting a newer local edit typed while Keep was in flight.
              const latestDraftConflict = conflictedDraftsRef.current.get(candidateId)
              const latestEntry = latestDraftConflict?.fields.get(fieldKey) ?? draftEntry
              const hasNewerLocalEdit = latestEntry.editSeq > nextEditSeq
              const preservedChange = hasNewerLocalEdit ? latestEntry.change : nextChange
              const preservedEditSeq = hasNewerLocalEdit ? latestEntry.editSeq : nextEditSeq
              if (latestDraftConflict) {
                const updatedFields = new Map(latestDraftConflict.fields)
                updatedFields.set(fieldKey, {
                  ...latestEntry,
                  change: preservedChange,
                  originalBefore: draftEntry.serverValue,
                  needsRefresh: true,
                  requiresConfirmation: true,
                  stagedExpectedVersion: expectedVersion,
                  decisionToken: allocateDecisionToken(),
                  editSeq: preservedEditSeq,
                })
                conflictedDraftsRef.current.set(candidateId, {
                  ...latestDraftConflict,
                  fields: updatedFields,
                })
              }
              await isolateDraftConflict(
                candidateId,
                {
                  sessionId: draftConflict.sessionId,
                  candidateId,
                  draftId: draftConflict.draftId,
                  expectedVersion,
                  fieldChanges: new Map([[fieldKey, preservedChange]]),
                  beforeValues: new Map([[fieldKey, draftEntry.serverValue]]),
                  editSeqs: new Map([[fieldKey, preservedEditSeq]]),
                },
                { forceRequiresConfirmation: true },
              )
              return false
            }

            if (mountedRef.current) {
              setWarningTracked(
                'Autosave could not reach the server. Your conflicted edit remains held back and can be confirmed again.',
              )
            }
            return false
          } finally {
            if (mountedRef.current) {
              setIsSaving(false)
            }
          }
        }

        const envelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
        const envelopeEntry = envelopeConflict?.fields.get(fieldKey)
        if (envelopeConflict && envelopeEntry) {
          if (
            envelopeEntry.needsRefresh
            || (
              snapshotEnvelopeEntry
              && (
                envelopeEntry.decisionToken !== reviewedEnvelopeDecisionToken
                || envelopeEntry.editSeq !== reviewedEnvelopeEditSeq
                || !areDraftFieldValuesEqual(envelopeEntry.serverValue, reviewedEnvelopeServerValue)
              )
            )
          ) {
            return false
          }

          const currentCandidate = latestWorkspaceRef.current.candidates.find(
            (candidate) => candidate.candidate_id === candidateId,
          )
          const currentField = currentCandidate
            ? findCandidateField(currentCandidate, fieldKey)
            : null
          const fallbackSeed = currentField?.seed_value ?? envelopeEntry.serverSeedValue
          const nextValue = override
            ? resolveChangeLocalValue(override, fallbackSeed)
            : envelopeEntry.patch.value
          const nextEditSeq = override ? allocateEditSeq() : envelopeEntry.editSeq
          const nextPatch: PendingEnvelopeFieldPatch = {
            ...envelopeEntry.patch,
            value: nextValue,
            editSeq: nextEditSeq,
            ...(override?.confirm_unresolved !== undefined
              ? { confirmUnresolved: override.confirm_unresolved }
              : {}),
          }
          if (override || !envelopeEntry.forcedRequiresConfirmation) {
            const updatedFields = new Map(envelopeConflict.fields)
            updatedFields.set(fieldKey, {
              ...envelopeEntry,
              patch: nextPatch,
              editSeq: nextEditSeq,
              forcedRequiresConfirmation: true,
            })
            conflictedEnvelopesRef.current.set(candidateId, {
              ...envelopeConflict,
              fields: updatedFields,
            })
            syncQueueAndConflictState()
            if (override && mountedRef.current) {
              commitWorkspace((current) =>
                applyDraftFieldChangesToWorkspace(
                  current,
                  candidateId,
                  envelopePatchesToDraftFieldChanges([nextPatch]),
                ),
              )
            }
          }

          if (mountedRef.current) {
            setIsSaving(true)
          }
          const latestRevision = envelopeConflict.expectedRevision
          try {
            const response = await patchCurationEnvelopeField({
              session_id: envelopeConflict.sessionId,
              envelope_id: nextPatch.envelopeId,
              expected_revision: latestRevision,
              object_id: nextPatch.objectId,
              field_path: nextPatch.fieldPath,
              operation: 'replace',
              before: envelopeEntry.serverValue ?? null,
              value: nextPatch.value ?? null,
              ...(nextPatch.confirmUnresolved ? { confirm_unresolved: true } : {}),
            })

            if (
              envelopeConflict.sessionId !== activeSessionIdRef.current
              || isResetMount(queryClient, mountIdRef.current)
            ) {
              return false
            }
            recordResolvedFieldSeq(
              queryClient,
              envelopeConflict.sessionId,
              candidateId,
              fieldKey,
              nextEditSeq,
            )
            if (
              !mountedRef.current
              || isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)
            ) {
              const hub = getOrCreateSessionHub(queryClient, envelopeConflict.sessionId)
              const resolution: PredecessorFieldResolution = {
                sessionId: envelopeConflict.sessionId,
                candidateId,
                fieldKey,
                persistenceKind: 'envelope',
                resolvedEditSeq: nextEditSeq,
                envelopeResponse: response,
              }
              if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
                hub.activeListener.onPredecessorFieldResolved(resolution)
              } else {
                const removed = removeResolvedFieldFromHubPersisted(
                  hub,
                  candidateId,
                  fieldKey,
                  'envelope',
                  nextEditSeq,
                )
                const fallbackConflict =
                  conflictedEnvelopesRef.current.get(candidateId) ?? envelopeConflict
                const fallbackEntry = fallbackConflict.fields.get(fieldKey) ?? envelopeEntry
                const localSnapshot: FieldRestoreSnapshot | null = !fallbackEntry.needsRefresh
                  ? {
                      value: fallbackEntry.serverValue,
                      seedValue: fallbackEntry.serverSeedValue,
                      dirty: fallbackEntry.serverDirty,
                      staleValidation: fallbackEntry.serverStaleValidation,
                      envelopeId: fallbackConflict.envelopeId,
                      revision: fallbackEntry.stagedExpectedRevision,
                    }
                  : null
                const fallbackSnapshot = pickFresherSnapshot(
                  removed.serverSnapshot,
                  localSnapshot,
                  'envelope',
                )
                if (fallbackSnapshot) {
                  resolution.staleRestoreSnapshot = fallbackSnapshot
                }
                hub.pendingResolutions.push(resolution)
              }
              return true
            }
            clearFieldRejected(candidateId, fieldKey)
            const currentTrackedRevision = envelopeRevisionsRef.current.get(response.envelope_id)
            const currentCandidateProjection = latestWorkspaceRef.current.candidates.find(
              (c) => c.candidate_id === candidateId,
            )?.projection_ref
            const currentCandidateRevision =
              currentCandidateProjection?.envelope_id === response.envelope_id
                ? currentCandidateProjection.envelope_revision
                : undefined
            const cachedWorkspace = getCachedWorkspace(queryClient, envelopeConflict.sessionId)
            const cachedProjection = cachedWorkspace?.candidates.find(
              (c) => c.candidate_id === candidateId,
            )?.projection_ref
            const cachedCandidateRevision =
              cachedProjection?.envelope_id === response.envelope_id
                ? cachedProjection.envelope_revision
                : undefined
            const knownEnvelopeRevision = [
              currentTrackedRevision,
              currentCandidateRevision,
              cachedCandidateRevision,
            ].reduce<number | undefined>(
              (acc, v) => (v === undefined ? acc : acc === undefined ? v : Math.max(acc, v)),
              undefined,
            )
            const isStaleConfirmResponse =
              knownEnvelopeRevision !== undefined
              && response.envelope_revision < knownEnvelopeRevision

            if (isStaleConfirmResponse) {
              // Workspace already advanced past this delayed Keep response: preserve the
              // newer authoritative revision and restore the newer server value instead of
              // leaving the obsolete Keep value displayed as saved.
              const latestEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
              const currentEntry = latestEnvelopeConflict?.fields.get(fieldKey)
              const hasNewerLocalEdit = Boolean(currentEntry && currentEntry.editSeq > nextEditSeq)
              if (!hasNewerLocalEdit && latestEnvelopeConflict) {
                const remainingFields = new Map(latestEnvelopeConflict.fields)
                remainingFields.delete(fieldKey)
                if (remainingFields.size === 0) {
                  conflictedEnvelopesRef.current.delete(candidateId)
                } else {
                  conflictedEnvelopesRef.current.set(candidateId, {
                    ...latestEnvelopeConflict,
                    fields: remainingFields,
                  })
                }
              }
              syncQueueAndConflictState()
              if (mountedRef.current) {
                if (!hasNewerLocalEdit) {
                  const restoreSource = currentEntry ?? envelopeEntry
                  const baseSnapshot: FieldRestoreSnapshot = {
                    value: restoreSource.serverValue,
                    seedValue: restoreSource.serverSeedValue,
                    dirty: restoreSource.serverDirty,
                    staleValidation: restoreSource.serverStaleValidation,
                    envelopeId: latestEnvelopeConflict?.envelopeId ?? envelopeConflict.envelopeId,
                    revision: restoreSource.stagedExpectedRevision,
                  }
                  const restoreSnapshot =
                    selectFreshFieldRestoreSnapshot(
                      baseSnapshot,
                      cachedWorkspace,
                      candidateId,
                      fieldKey,
                      'envelope',
                    ) ?? baseSnapshot
                  commitWorkspace((currentWorkspace) =>
                    reapplyUnsavedChangesToWorkspace(
                      restoreFieldIfNotStale(
                        currentWorkspace,
                        candidateId,
                        fieldKey,
                        restoreSnapshot,
                        'envelope',
                      ),
                    ),
                  )
                }
                syncWarningAfterResolution()
              }
              return true
            }

            envelopeRevisionsRef.current.set(response.envelope_id, response.envelope_revision)
            let newerEnvelopeQueuedWhileConfirmInFlight: ConflictedEnvelopeFieldEntry | null = null
            const latestEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
            if (latestEnvelopeConflict) {
              const currentEntry = latestEnvelopeConflict.fields.get(fieldKey)
              if (currentEntry && currentEntry.editSeq > nextEditSeq) {
                newerEnvelopeQueuedWhileConfirmInFlight = currentEntry
              }
              const remainingFields = new Map(latestEnvelopeConflict.fields)
              remainingFields.delete(fieldKey)
              if (remainingFields.size === 0) {
                conflictedEnvelopesRef.current.delete(candidateId)
              } else {
                conflictedEnvelopesRef.current.set(candidateId, {
                  ...latestEnvelopeConflict,
                  fields: remainingFields,
                })
              }
            }
            advanceEnvelopeRevisionOnConflicts(response.envelope_id, response.envelope_revision)
            reconcileSavedEnvelopeNeedsRefresh(response)

            const nextPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
            if (
              nextPendingEnvelope
              && nextPendingEnvelope.expectedRevision === response.envelope_revision
            ) {
              upsertPendingEnvelope(
                pendingEnvelopesRef.current,
                updatePendingEnvelopeRevision(nextPendingEnvelope, response.envelope_revision),
              )
            }
            if (newerEnvelopeQueuedWhileConfirmInFlight) {
              const confirmedCandidate = response.candidates.find(
                (candidate) => candidate.candidate_id === candidateId,
              )
              const confirmedField = confirmedCandidate
                ? findCandidateField(confirmedCandidate, fieldKey)
                : null
              const confirmedServerValue = confirmedField?.value ?? nextPatch.value ?? null
              const promotedPatch: PendingEnvelopeFieldPatch = {
                ...newerEnvelopeQueuedWhileConfirmInFlight.patch,
                expectedRevision: response.envelope_revision,
                before: confirmedServerValue,
                editSeq: newerEnvelopeQueuedWhileConfirmInFlight.editSeq,
              }
              const currentPending = pendingEnvelopesRef.current.get(candidateId) ?? {
                sessionId: envelopeConflict.sessionId,
                candidateId,
                envelopeId: response.envelope_id,
                objectId: envelopeConflict.objectId,
                expectedRevision: response.envelope_revision,
                fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
              }
              upsertPendingEnvelope(
                pendingEnvelopesRef.current,
                mergePendingEnvelopePatches(
                  updatePendingEnvelopeRevision(currentPending, response.envelope_revision),
                  [promotedPatch],
                ),
              )
              scheduleAutosaveRef.current?.(candidateId)
            }

            syncQueueAndConflictState()
            if (mountedRef.current) {
              applySavedEnvelopePatch(response)
              syncWarningAfterResolution()
            }
            return true
          } catch (error) {
            if (isResetMount(queryClient, mountIdRef.current)) {
              return false
            }
            if (isVersionConflict(error)) {
              const latestEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
              const latestEntry = latestEnvelopeConflict?.fields.get(fieldKey) ?? envelopeEntry
              const hasNewerLocalEdit = latestEntry.editSeq > nextEditSeq
              const preservedPatch: PendingEnvelopeFieldPatch = hasNewerLocalEdit
                ? {
                    ...latestEntry.patch,
                    expectedRevision: latestRevision,
                    before: envelopeEntry.serverValue ?? null,
                    editSeq: latestEntry.editSeq,
                  }
                : {
                    ...nextPatch,
                    expectedRevision: latestRevision,
                    before: envelopeEntry.serverValue ?? null,
                    editSeq: nextEditSeq,
                  }
              const preservedEditSeq = hasNewerLocalEdit ? latestEntry.editSeq : nextEditSeq
              if (latestEnvelopeConflict) {
                const updatedFields = new Map(latestEnvelopeConflict.fields)
                updatedFields.set(fieldKey, {
                  ...latestEntry,
                  patch: preservedPatch,
                  originalBefore: envelopeEntry.serverValue ?? null,
                  needsRefresh: true,
                  requiresConfirmation: true,
                  stagedExpectedRevision: latestRevision,
                  decisionToken: allocateDecisionToken(),
                  editSeq: preservedEditSeq,
                })
                conflictedEnvelopesRef.current.set(candidateId, {
                  ...latestEnvelopeConflict,
                  fields: updatedFields,
                })
              }
              await isolateEnvelopeConflict(
                candidateId,
                {
                  sessionId: envelopeConflict.sessionId,
                  candidateId,
                  envelopeId: envelopeConflict.envelopeId,
                  objectId: envelopeConflict.objectId,
                  expectedRevision: latestRevision,
                  fieldPatches: new Map([[preservedPatch.fieldPath, preservedPatch]]),
                },
                preservedPatch.fieldPath,
                { forceRequiresConfirmation: true },
              )
              return false
            }

            if (isRejectedEdit(error)) {
              // Keep the conflict isolated (do NOT delete it) so the curator's
              // held edit is never silently discarded without explicit Discard.
              markFieldRejected(candidateId, fieldKey)
              await refreshAfterRejectedEnvelopeEdit(
                candidateId,
                {
                  sessionId: envelopeConflict.sessionId,
                  candidateId,
                  envelopeId: envelopeConflict.envelopeId,
                  objectId: envelopeConflict.objectId,
                  expectedRevision: latestRevision,
                  fieldPatches: new Map(),
                },
              )
              if (mountedRef.current) {
                setWarningTracked(
                  error.status === 404
                    ? UNAVAILABLE_RECORD_WARNING
                    : `This change was not saved: ${error.message}`,
                )
              }
              return false
            }

            if (mountedRef.current) {
              setWarningTracked(
                'Autosave could not patch the envelope field. Your conflicted edit remains held back and can be confirmed again.',
              )
            }
            return false
          } finally {
            if (mountedRef.current) {
              setIsSaving(false)
            }
          }
        }

        return true
      })
      trackSave(runConfirm)
      return runConfirm
    },
    [
      advanceEnvelopeRevisionOnConflicts,
      applySavedEnvelopePatch,
      clearFieldRejected,
      commitWorkspace,
      isolateDraftConflict,
      isolateEnvelopeConflict,
      markFieldRejected,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      reconcileSavedEnvelopeNeedsRefresh,
      refreshAfterRejectedEnvelopeEdit,
      refreshFieldConflict,
      setWarningTracked,
      syncQueueAndConflictState,
      syncWarningAfterResolution,
      trackSave,
    ],
  )

  const discardFieldConflict = useCallback(
    async (candidateId: string, fieldKey: string): Promise<boolean> => {
      const snapshotDraftConflict = conflictedDraftsRef.current.get(candidateId)
      const snapshotDraftEntry = snapshotDraftConflict?.fields.get(fieldKey)
      const snapshotEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
      const snapshotEnvelopeEntry = snapshotEnvelopeConflict?.fields.get(fieldKey)
      const targetDraftEditSeq = snapshotDraftEntry?.editSeq
      const targetEnvelopeEditSeq = snapshotEnvelopeEntry?.editSeq
      const initialPendingDiscardSeq =
        snapshotDraftEntry?.needsRefresh
          ? snapshotDraftEntry.editSeq
          : snapshotEnvelopeEntry?.needsRefresh
            ? snapshotEnvelopeEntry.editSeq
            : null
      const initialDiscardSessionId = activeSessionIdRef.current
      if (initialPendingDiscardSeq !== null) {
        addPendingDiscardSeq(
          queryClient,
          initialDiscardSessionId,
          candidateId,
          fieldKey,
          initialPendingDiscardSeq,
        )
      }

      const removePendingDraftField = (maxEditSeq: number): boolean => {
        const pending = pendingDraftsRef.current.get(candidateId)
        if (!pending || !pending.fieldChanges.has(fieldKey)) {
          return false
        }
        const pendingSeq = pending.editSeqs?.get(fieldKey)
        if (pendingSeq !== undefined && pendingSeq > maxEditSeq) {
          return false
        }
        const remainingChanges = new Map(pending.fieldChanges)
        const remainingBefore = new Map(pending.beforeValues)
        const remainingEditSeqs = new Map(pending.editSeqs ?? [])
        const remainingFieldExpectedVersions = new Map(pending.fieldExpectedVersions ?? [])
        remainingChanges.delete(fieldKey)
        remainingBefore.delete(fieldKey)
        remainingEditSeqs.delete(fieldKey)
        remainingFieldExpectedVersions.delete(fieldKey)
        upsertPendingDraft(pendingDraftsRef.current, {
          ...pending,
          fieldChanges: remainingChanges,
          beforeValues: remainingBefore,
          editSeqs: remainingEditSeqs,
          fieldExpectedVersions: remainingFieldExpectedVersions,
        })
        return true
      }

      const removePendingEnvelopeField = (maxEditSeq: number): boolean => {
        const pending = pendingEnvelopesRef.current.get(candidateId)
        if (!pending) {
          return false
        }
        let removed = false
        const remainingPatches = new Map<string, PendingEnvelopeFieldPatch>()
        for (const [path, patch] of pending.fieldPatches.entries()) {
          if (
            patch.fieldKey === fieldKey
            && (patch.editSeq === undefined || patch.editSeq <= maxEditSeq)
          ) {
            removed = true
            continue
          }
          remainingPatches.set(path, patch)
        }
        if (removed) {
          upsertPendingEnvelope(pendingEnvelopesRef.current, {
            ...pending,
            fieldPatches: remainingPatches,
          })
        }
        return removed
      }

      const runDiscard = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        try {
        const draftConflict = conflictedDraftsRef.current.get(candidateId)
        const draftEntry = draftConflict?.fields.get(fieldKey)
        if (draftConflict && draftEntry) {
          if (targetDraftEditSeq !== undefined && draftEntry.editSeq > targetDraftEditSeq) {
            return false
          }
          const discardedEditSeq = targetDraftEditSeq ?? draftEntry.editSeq
          if (draftEntry.needsRefresh) {
            addPendingDiscardSeq(
              queryClient,
              draftConflict.sessionId,
              candidateId,
              fieldKey,
              discardedEditSeq,
            )
            if (mountedRef.current) {
              setIsSaving(true)
            }
            let recoveredCandidateIds: string[] = []
            try {
              const authoritativeWorkspace = await readWorkspace(draftConflict.sessionId)
              if (
                authoritativeWorkspace.session.session_id !== activeSessionIdRef.current
                || isResetMount(queryClient, mountIdRef.current)
              ) {
                return false
              }
              recordResolvedFieldSeq(
                queryClient,
                draftConflict.sessionId,
                candidateId,
                fieldKey,
                discardedEditSeq,
              )
              if (
                !mountedRef.current
                || isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)
              ) {
                const hub = getOrCreateSessionHub(queryClient, draftConflict.sessionId)
                const resolution: PredecessorFieldResolution = {
                  sessionId: draftConflict.sessionId,
                  candidateId,
                  fieldKey,
                  persistenceKind: 'draft',
                  resolvedEditSeq: discardedEditSeq,
                  authoritativeWorkspace,
                }
                if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
                  hub.activeListener.onPredecessorFieldResolved(resolution)
                } else {
                  const removed = removeResolvedFieldFromHubPersisted(
                    hub,
                    candidateId,
                    fieldKey,
                    'draft',
                    discardedEditSeq,
                  )
                  const fallbackConflict = conflictedDraftsRef.current.get(candidateId) ?? draftConflict
                  const fallbackEntry = fallbackConflict.fields.get(fieldKey) ?? draftEntry
                  const localSnapshot: FieldRestoreSnapshot | null = !fallbackEntry.needsRefresh
                    ? {
                        value: fallbackEntry.serverValue,
                        seedValue: fallbackEntry.serverSeedValue,
                        dirty: fallbackEntry.serverDirty,
                        staleValidation: fallbackEntry.serverStaleValidation,
                        version:
                          fallbackEntry.stagedExpectedVersion ?? fallbackConflict.expectedVersion,
                      }
                    : null
                  const fallbackSnapshot = pickFresherSnapshot(
                    removed.serverSnapshot,
                    localSnapshot,
                    'draft',
                  )
                  if (fallbackSnapshot) {
                    resolution.staleRestoreSnapshot = fallbackSnapshot
                  }
                  hub.pendingResolutions.push(resolution)
                }
                return true
              }
              const latestDraftConflict = conflictedDraftsRef.current.get(candidateId)
              const currentConflictEntry = latestDraftConflict?.fields.get(fieldKey)
              const currentPendingDraft = pendingDraftsRef.current.get(candidateId)
              let priorServerSnapshot: FieldRestoreSnapshot | null = null
              if (currentConflictEntry && !currentConflictEntry.needsRefresh) {
                priorServerSnapshot = {
                  value: currentConflictEntry.serverValue,
                  seedValue: currentConflictEntry.serverSeedValue,
                  dirty: currentConflictEntry.serverDirty,
                  staleValidation: currentConflictEntry.serverStaleValidation,
                  version:
                    currentConflictEntry.stagedExpectedVersion
                    ?? latestDraftConflict?.expectedVersion
                    ?? draftConflict.expectedVersion,
                }
              } else if (currentPendingDraft?.beforeValues.has(fieldKey)) {
                const beforeValue = currentPendingDraft.beforeValues.get(fieldKey) ?? null
                const currentCandidate = latestWorkspaceRef.current.candidates.find(
                  (c) => c.candidate_id === candidateId,
                )
                const currentField = currentCandidate
                  ? findCandidateField(currentCandidate, fieldKey)
                  : null
                const seedValue = currentField?.seed_value ?? null
                priorServerSnapshot = {
                  value: beforeValue,
                  seedValue,
                  dirty: !areDraftFieldValuesEqual(beforeValue, seedValue),
                  staleValidation: false,
                  version:
                    currentPendingDraft.fieldExpectedVersions?.get(fieldKey)
                    ?? currentPendingDraft.expectedVersion,
                }
              }
              let removedField = false
              if (latestDraftConflict) {
                // Never delete a newer edit typed while Discard's GET was in flight.
                if (!currentConflictEntry || currentConflictEntry.editSeq <= discardedEditSeq) {
                  if (currentConflictEntry) {
                    removedField = true
                  }
                  const remainingFields = new Map(latestDraftConflict.fields)
                  remainingFields.delete(fieldKey)
                  if (remainingFields.size === 0) {
                    conflictedDraftsRef.current.delete(candidateId)
                  } else {
                    conflictedDraftsRef.current.set(candidateId, {
                      ...latestDraftConflict,
                      fields: remainingFields,
                    })
                  }
                }
              }
              // Also drop from pendingDraftsRef in case an external workspace
              // replacement moved this field out of conflictedDraftsRef while GET was in flight.
              if (removePendingDraftField(discardedEditSeq)) {
                removedField = true
              }
              clearFieldRejected(candidateId, fieldKey)
              if (
                wouldRegressWorkspace(
                  authoritativeWorkspace,
                  latestWorkspaceRef.current,
                  draftVersionsRef.current,
                  envelopeRevisionsRef.current,
                  queryClient,
                )
              ) {
                syncQueueAndConflictState()
                if (mountedRef.current) {
                  const snapshot = selectFreshFieldRestoreSnapshot(
                    priorServerSnapshot,
                    getCachedWorkspace(queryClient, activeSessionIdRef.current),
                    candidateId,
                    fieldKey,
                    'draft',
                  )
                  if (removedField && snapshot) {
                    commitWorkspace((current) =>
                      reapplyUnsavedChangesToWorkspace(
                        restoreFieldIfNotStale(current, candidateId, fieldKey, snapshot, 'draft'),
                      ),
                    )
                  }
                  syncWarningAfterResolution()
                }
              } else {
                const reconciled = reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
                  fromAuthoritativeFetch: true,
                })
                recoveredCandidateIds = reconciled.recoveredCandidateIds
                syncQueueAndConflictState()
                if (mountedRef.current) {
                  commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
                  syncWarningAfterResolution()
                }
              }
            } catch {
              if (mountedRef.current) {
                setWarningTracked(
                  'Could not load the server version to discard this edit. Retry when connected.',
                )
              }
              return false
            } finally {
              removePendingDiscardSeq(
                queryClient,
                draftConflict.sessionId,
                candidateId,
                fieldKey,
                discardedEditSeq,
              )
              if (initialPendingDiscardSeq !== null) {
                removePendingDiscardSeq(
                  queryClient,
                  initialDiscardSessionId,
                  candidateId,
                  fieldKey,
                  initialPendingDiscardSeq,
                )
              }
              if (mountedRef.current) {
                setIsSaving(false)
              }
            }

            // Flush any unchanged sibling edits recovered by the authoritative refresh
            // so they are never stranded in pendingDraftsRef.
            if (
              !isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)
              && pendingDraftsRef.current.has(candidateId)
            ) {
              await flushPendingCandidate(candidateId)
            }
            for (const recoveredId of recoveredCandidateIds) {
              if (recoveredId !== candidateId) {
                scheduleAutosaveRef.current?.(recoveredId)
              }
            }
            return true
          }

          recordResolvedFieldSeq(
            queryClient,
            draftConflict.sessionId,
            candidateId,
            fieldKey,
            discardedEditSeq,
          )
          const draftRestoreSnapshot: FieldRestoreSnapshot = {
            value: draftEntry.serverValue,
            seedValue: draftEntry.serverSeedValue,
            dirty: draftEntry.serverDirty,
            staleValidation: draftEntry.serverStaleValidation,
            version: draftEntry.stagedExpectedVersion ?? draftConflict.expectedVersion,
          }
          if (
            !mountedRef.current
            || isSupersededSessionOwner(queryClient, draftConflict.sessionId, mountIdRef.current)
          ) {
            const hub = getOrCreateSessionHub(queryClient, draftConflict.sessionId)
            const resolution: PredecessorFieldResolution = {
              sessionId: draftConflict.sessionId,
              candidateId,
              fieldKey,
              persistenceKind: 'draft',
              resolvedEditSeq: discardedEditSeq,
              restoreValues: draftRestoreSnapshot,
            }
            if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
              hub.activeListener.onPredecessorFieldResolved(resolution)
            } else {
              const removed = removeResolvedFieldFromHubPersisted(
                hub,
                candidateId,
                fieldKey,
                'draft',
                discardedEditSeq,
              )
              resolution.restoreValues =
                pickFresherSnapshot(removed.serverSnapshot, draftRestoreSnapshot, 'draft')
                ?? draftRestoreSnapshot
              hub.pendingResolutions.push(resolution)
            }
            return true
          }
          const latestDraftConflict = conflictedDraftsRef.current.get(candidateId)
          const currentDraftEntry = latestDraftConflict?.fields.get(fieldKey)
          const hasNewerLocalDraftEdit = Boolean(
            currentDraftEntry && currentDraftEntry.editSeq > discardedEditSeq,
          )
          if (latestDraftConflict && !hasNewerLocalDraftEdit) {
            const remainingFields = new Map(latestDraftConflict.fields)
            remainingFields.delete(fieldKey)
            if (remainingFields.size === 0) {
              conflictedDraftsRef.current.delete(candidateId)
            } else {
              conflictedDraftsRef.current.set(candidateId, {
                ...latestDraftConflict,
                fields: remainingFields,
              })
            }
          }
          removePendingDraftField(discardedEditSeq)
          clearFieldRejected(candidateId, fieldKey)
          syncQueueAndConflictState()
          if (mountedRef.current) {
            if (!hasNewerLocalDraftEdit) {
              const cachedWorkspace = getCachedWorkspace(queryClient, draftConflict.sessionId)
              const restoreSnapshot =
                selectFreshFieldRestoreSnapshot(
                  draftRestoreSnapshot,
                  cachedWorkspace,
                  candidateId,
                  fieldKey,
                  'draft',
                ) ?? draftRestoreSnapshot
              commitWorkspace((current) =>
                reapplyUnsavedChangesToWorkspace(
                  restoreFieldIfNotStale(current, candidateId, fieldKey, restoreSnapshot, 'draft'),
                ),
              )
            }
            syncWarningAfterResolution()
          }
          return true
        }

        const envelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
        const envelopeEntry = envelopeConflict?.fields.get(fieldKey)
        if (envelopeConflict && envelopeEntry) {
          if (targetEnvelopeEditSeq !== undefined && envelopeEntry.editSeq > targetEnvelopeEditSeq) {
            return false
          }
          const discardedEditSeq = targetEnvelopeEditSeq ?? envelopeEntry.editSeq
          if (envelopeEntry.needsRefresh) {
            addPendingDiscardSeq(
              queryClient,
              envelopeConflict.sessionId,
              candidateId,
              fieldKey,
              discardedEditSeq,
            )
            if (mountedRef.current) {
              setIsSaving(true)
            }
            let recoveredCandidateIds: string[] = []
            try {
              const authoritativeWorkspace = await readWorkspace(envelopeConflict.sessionId)
              if (
                authoritativeWorkspace.session.session_id !== activeSessionIdRef.current
                || isResetMount(queryClient, mountIdRef.current)
              ) {
                return false
              }
              recordResolvedFieldSeq(
                queryClient,
                envelopeConflict.sessionId,
                candidateId,
                fieldKey,
                discardedEditSeq,
              )
              if (
                !mountedRef.current
                || isSupersededSessionOwner(
                  queryClient,
                  envelopeConflict.sessionId,
                  mountIdRef.current,
                )
              ) {
                const hub = getOrCreateSessionHub(queryClient, envelopeConflict.sessionId)
                const resolution: PredecessorFieldResolution = {
                  sessionId: envelopeConflict.sessionId,
                  candidateId,
                  fieldKey,
                  persistenceKind: 'envelope',
                  resolvedEditSeq: discardedEditSeq,
                  authoritativeWorkspace,
                }
                if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
                  hub.activeListener.onPredecessorFieldResolved(resolution)
                } else {
                  const removed = removeResolvedFieldFromHubPersisted(
                    hub,
                    candidateId,
                    fieldKey,
                    'envelope',
                    discardedEditSeq,
                  )
                  const fallbackConflict =
                    conflictedEnvelopesRef.current.get(candidateId) ?? envelopeConflict
                  const fallbackEntry = fallbackConflict.fields.get(fieldKey) ?? envelopeEntry
                  const localSnapshot: FieldRestoreSnapshot | null = !fallbackEntry.needsRefresh
                    ? {
                        value: fallbackEntry.serverValue,
                        seedValue: fallbackEntry.serverSeedValue,
                        dirty: fallbackEntry.serverDirty,
                        staleValidation: fallbackEntry.serverStaleValidation,
                        envelopeId: fallbackConflict.envelopeId,
                        revision: fallbackEntry.stagedExpectedRevision,
                      }
                    : null
                  const fallbackSnapshot = pickFresherSnapshot(
                    removed.serverSnapshot,
                    localSnapshot,
                    'envelope',
                  )
                  if (fallbackSnapshot) {
                    resolution.staleRestoreSnapshot = fallbackSnapshot
                  }
                  hub.pendingResolutions.push(resolution)
                }
                return true
              }
              const latestEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
              const currentConflictEntry = latestEnvelopeConflict?.fields.get(fieldKey)
              const currentPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
              let priorServerSnapshot: FieldRestoreSnapshot | null = null
              if (currentConflictEntry && !currentConflictEntry.needsRefresh) {
                priorServerSnapshot = {
                  value: currentConflictEntry.serverValue,
                  seedValue: currentConflictEntry.serverSeedValue,
                  dirty: currentConflictEntry.serverDirty,
                  staleValidation: currentConflictEntry.serverStaleValidation,
                  envelopeId: latestEnvelopeConflict?.envelopeId ?? envelopeConflict.envelopeId,
                  revision: currentConflictEntry.stagedExpectedRevision,
                }
              } else if (currentPendingEnvelope) {
                for (const patch of currentPendingEnvelope.fieldPatches.values()) {
                  if (patch.fieldKey === fieldKey) {
                    const beforeValue = patch.before ?? null
                    const currentCandidate = latestWorkspaceRef.current.candidates.find(
                      (c) => c.candidate_id === candidateId,
                    )
                    const currentField = currentCandidate
                      ? findCandidateField(currentCandidate, fieldKey)
                      : null
                    const seedValue = currentField?.seed_value ?? null
                    priorServerSnapshot = {
                      value: beforeValue,
                      seedValue,
                      dirty: !areDraftFieldValuesEqual(beforeValue, seedValue),
                      staleValidation: false,
                      envelopeId: patch.envelopeId,
                      revision: patch.expectedRevision,
                    }
                    break
                  }
                }
              }
              let removedField = false
              if (latestEnvelopeConflict) {
                // Never delete a newer edit typed while Discard's GET was in flight.
                if (!currentConflictEntry || currentConflictEntry.editSeq <= discardedEditSeq) {
                  if (currentConflictEntry) {
                    removedField = true
                  }
                  const remainingFields = new Map(latestEnvelopeConflict.fields)
                  remainingFields.delete(fieldKey)
                  if (remainingFields.size === 0) {
                    conflictedEnvelopesRef.current.delete(candidateId)
                  } else {
                    conflictedEnvelopesRef.current.set(candidateId, {
                      ...latestEnvelopeConflict,
                      fields: remainingFields,
                    })
                  }
                }
              }
              // Also drop from pendingEnvelopesRef in case an external workspace
              // replacement moved this field out of conflictedEnvelopesRef while GET was in flight.
              if (removePendingEnvelopeField(discardedEditSeq)) {
                removedField = true
              }
              clearFieldRejected(candidateId, fieldKey)
              if (
                wouldRegressWorkspace(
                  authoritativeWorkspace,
                  latestWorkspaceRef.current,
                  draftVersionsRef.current,
                  envelopeRevisionsRef.current,
                  queryClient,
                )
              ) {
                syncQueueAndConflictState()
                if (mountedRef.current) {
                  const snapshot = selectFreshFieldRestoreSnapshot(
                    priorServerSnapshot,
                    getCachedWorkspace(queryClient, activeSessionIdRef.current),
                    candidateId,
                    fieldKey,
                    'envelope',
                  )
                  if (removedField && snapshot) {
                    commitWorkspace((current) =>
                      reapplyUnsavedChangesToWorkspace(
                        restoreFieldIfNotStale(current, candidateId, fieldKey, snapshot, 'envelope'),
                      ),
                    )
                  }
                  syncWarningAfterResolution()
                }
              } else {
                const reconciled = reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
                  fromAuthoritativeFetch: true,
                })
                recoveredCandidateIds = reconciled.recoveredCandidateIds
                syncQueueAndConflictState()
                if (mountedRef.current) {
                  commitWorkspace(reapplyUnsavedChangesToWorkspace(authoritativeWorkspace))
                  syncWarningAfterResolution()
                }
              }
            } catch {
              if (mountedRef.current) {
                setWarningTracked(
                  'Could not load the server revision to discard this edit. Retry when connected.',
                )
              }
              return false
            } finally {
              removePendingDiscardSeq(
                queryClient,
                envelopeConflict.sessionId,
                candidateId,
                fieldKey,
                discardedEditSeq,
              )
              if (initialPendingDiscardSeq !== null) {
                removePendingDiscardSeq(
                  queryClient,
                  initialDiscardSessionId,
                  candidateId,
                  fieldKey,
                  initialPendingDiscardSeq,
                )
              }
              if (mountedRef.current) {
                setIsSaving(false)
              }
            }

            if (
              !isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)
              && pendingEnvelopesRef.current.has(candidateId)
            ) {
              await flushPendingEnvelopeCandidate(candidateId)
            }
            for (const recoveredId of recoveredCandidateIds) {
              if (recoveredId !== candidateId) {
                scheduleAutosaveRef.current?.(recoveredId)
              }
            }
            return true
          }

          recordResolvedFieldSeq(
            queryClient,
            envelopeConflict.sessionId,
            candidateId,
            fieldKey,
            discardedEditSeq,
          )
          const envelopeRestoreSnapshot: FieldRestoreSnapshot = {
            value: envelopeEntry.serverValue,
            seedValue: envelopeEntry.serverSeedValue,
            dirty: envelopeEntry.serverDirty,
            staleValidation: envelopeEntry.serverStaleValidation,
            envelopeId: envelopeConflict.envelopeId,
            revision: envelopeEntry.stagedExpectedRevision,
          }
          if (
            !mountedRef.current
            || isSupersededSessionOwner(queryClient, envelopeConflict.sessionId, mountIdRef.current)
          ) {
            const hub = getOrCreateSessionHub(queryClient, envelopeConflict.sessionId)
            const resolution: PredecessorFieldResolution = {
              sessionId: envelopeConflict.sessionId,
              candidateId,
              fieldKey,
              persistenceKind: 'envelope',
              resolvedEditSeq: discardedEditSeq,
              restoreValues: envelopeRestoreSnapshot,
            }
            if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
              hub.activeListener.onPredecessorFieldResolved(resolution)
            } else {
              const removed = removeResolvedFieldFromHubPersisted(
                hub,
                candidateId,
                fieldKey,
                'envelope',
                discardedEditSeq,
              )
              resolution.restoreValues =
                pickFresherSnapshot(removed.serverSnapshot, envelopeRestoreSnapshot, 'envelope')
                ?? envelopeRestoreSnapshot
              hub.pendingResolutions.push(resolution)
            }
            return true
          }
          const latestEnvelopeConflict = conflictedEnvelopesRef.current.get(candidateId)
          const currentEnvelopeEntry = latestEnvelopeConflict?.fields.get(fieldKey)
          const hasNewerLocalEnvelopeEdit = Boolean(
            currentEnvelopeEntry && currentEnvelopeEntry.editSeq > discardedEditSeq,
          )
          if (latestEnvelopeConflict && !hasNewerLocalEnvelopeEdit) {
            const remainingFields = new Map(latestEnvelopeConflict.fields)
            remainingFields.delete(fieldKey)
            if (remainingFields.size === 0) {
              conflictedEnvelopesRef.current.delete(candidateId)
            } else {
              conflictedEnvelopesRef.current.set(candidateId, {
                ...latestEnvelopeConflict,
                fields: remainingFields,
              })
            }
          }
          removePendingEnvelopeField(discardedEditSeq)
          clearFieldRejected(candidateId, fieldKey)
          syncQueueAndConflictState()
          if (mountedRef.current) {
            if (!hasNewerLocalEnvelopeEdit) {
              const cachedWorkspace = getCachedWorkspace(queryClient, envelopeConflict.sessionId)
              const restoreSnapshot =
                selectFreshFieldRestoreSnapshot(
                  envelopeRestoreSnapshot,
                  cachedWorkspace,
                  candidateId,
                  fieldKey,
                  'envelope',
                ) ?? envelopeRestoreSnapshot
              commitWorkspace((current) =>
                reapplyUnsavedChangesToWorkspace(
                  restoreFieldIfNotStale(
                    current,
                    candidateId,
                    fieldKey,
                    restoreSnapshot,
                    'envelope',
                  ),
                ),
              )
            }
            syncWarningAfterResolution()
          }
          return true
        }

        // If an external workspace replacement promoted the conflicted field back
        // to pending while this discard was queued, still honor the discard.
        if (snapshotDraftEntry) {
          const pending = pendingDraftsRef.current.get(candidateId)
          const pendingSeq = pending?.editSeqs?.get(fieldKey)
          if (pendingSeq !== undefined && pendingSeq > snapshotDraftEntry.editSeq) {
            return false
          }
          const sessionId = snapshotDraftConflict?.sessionId ?? activeSessionIdRef.current
          recordResolvedFieldSeq(
            queryClient,
            sessionId,
            candidateId,
            fieldKey,
            snapshotDraftEntry.editSeq,
          )
          const restoreValue = pending?.beforeValues.get(fieldKey) ?? snapshotDraftEntry.serverValue
          const baseSnapshot: FieldRestoreSnapshot = {
            value: restoreValue,
            seedValue: snapshotDraftEntry.serverSeedValue,
            dirty: snapshotDraftEntry.serverDirty,
            staleValidation: snapshotDraftEntry.serverStaleValidation,
            version:
              pending?.fieldExpectedVersions?.get(fieldKey)
              ?? pending?.expectedVersion
              ?? snapshotDraftEntry.stagedExpectedVersion
              ?? snapshotDraftConflict?.expectedVersion,
          }
          if (!mountedRef.current || isSupersededSessionOwner(queryClient, sessionId, mountIdRef.current)) {
            const hub = getOrCreateSessionHub(queryClient, sessionId)
            const resolution: PredecessorFieldResolution = {
              sessionId,
              candidateId,
              fieldKey,
              persistenceKind: 'draft',
              resolvedEditSeq: snapshotDraftEntry.editSeq,
              restoreValues: baseSnapshot,
            }
            if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
              hub.activeListener.onPredecessorFieldResolved(resolution)
            } else {
              const removed = removeResolvedFieldFromHubPersisted(
                hub,
                candidateId,
                fieldKey,
                'draft',
                snapshotDraftEntry.editSeq,
              )
              resolution.restoreValues =
                pickFresherSnapshot(removed.serverSnapshot, baseSnapshot, 'draft') ?? baseSnapshot
              hub.pendingResolutions.push(resolution)
            }
            return true
          }
          if (removePendingDraftField(snapshotDraftEntry.editSeq)) {
            clearFieldRejected(candidateId, fieldKey)
            syncQueueAndConflictState()
            if (mountedRef.current) {
              const restoreSnapshot =
                selectFreshFieldRestoreSnapshot(
                  baseSnapshot,
                  getCachedWorkspace(queryClient, sessionId),
                  candidateId,
                  fieldKey,
                  'draft',
                ) ?? baseSnapshot
              commitWorkspace((current) =>
                reapplyUnsavedChangesToWorkspace(
                  restoreFieldIfNotStale(current, candidateId, fieldKey, restoreSnapshot, 'draft'),
                ),
              )
              syncWarningAfterResolution()
            }
          }
          if (pendingDraftsRef.current.has(candidateId)) {
            await flushPendingCandidate(candidateId)
          }
          return true
        }

        if (snapshotEnvelopeEntry) {
          const pending = pendingEnvelopesRef.current.get(candidateId)
          if (pending) {
            for (const patch of pending.fieldPatches.values()) {
              if (
                patch.fieldKey === fieldKey
                && patch.editSeq !== undefined
                && patch.editSeq > snapshotEnvelopeEntry.editSeq
              ) {
                return false
              }
            }
          }
          const sessionId = snapshotEnvelopeConflict?.sessionId ?? activeSessionIdRef.current
          recordResolvedFieldSeq(
            queryClient,
            sessionId,
            candidateId,
            fieldKey,
            snapshotEnvelopeEntry.editSeq,
          )
          let restoreValue = snapshotEnvelopeEntry.serverValue
          let snapshotEnvelopeId = snapshotEnvelopeConflict?.envelopeId
          let snapshotRevision = snapshotEnvelopeEntry.stagedExpectedRevision
          if (pending) {
            for (const patch of pending.fieldPatches.values()) {
              if (patch.fieldKey === fieldKey) {
                restoreValue = patch.before ?? snapshotEnvelopeEntry.serverValue
                snapshotEnvelopeId = patch.envelopeId
                snapshotRevision = patch.expectedRevision
                break
              }
            }
          }
          const baseSnapshot: FieldRestoreSnapshot = {
            value: restoreValue,
            seedValue: snapshotEnvelopeEntry.serverSeedValue,
            dirty: snapshotEnvelopeEntry.serverDirty,
            staleValidation: snapshotEnvelopeEntry.serverStaleValidation,
            envelopeId: snapshotEnvelopeId,
            revision: snapshotRevision,
          }
          if (!mountedRef.current || isSupersededSessionOwner(queryClient, sessionId, mountIdRef.current)) {
            const hub = getOrCreateSessionHub(queryClient, sessionId)
            const resolution: PredecessorFieldResolution = {
              sessionId,
              candidateId,
              fieldKey,
              persistenceKind: 'envelope',
              resolvedEditSeq: snapshotEnvelopeEntry.editSeq,
              restoreValues: baseSnapshot,
            }
            if (hub.activeListener && hub.activeListener.mountId !== mountIdRef.current) {
              hub.activeListener.onPredecessorFieldResolved(resolution)
            } else {
              const removed = removeResolvedFieldFromHubPersisted(
                hub,
                candidateId,
                fieldKey,
                'envelope',
                snapshotEnvelopeEntry.editSeq,
              )
              resolution.restoreValues =
                pickFresherSnapshot(removed.serverSnapshot, baseSnapshot, 'envelope') ?? baseSnapshot
              hub.pendingResolutions.push(resolution)
            }
            return true
          }
          if (removePendingEnvelopeField(snapshotEnvelopeEntry.editSeq)) {
            clearFieldRejected(candidateId, fieldKey)
            syncQueueAndConflictState()
            if (mountedRef.current) {
              const restoreSnapshot =
                selectFreshFieldRestoreSnapshot(
                  baseSnapshot,
                  getCachedWorkspace(queryClient, sessionId),
                  candidateId,
                  fieldKey,
                  'envelope',
                ) ?? baseSnapshot
              commitWorkspace((current) =>
                reapplyUnsavedChangesToWorkspace(
                  restoreFieldIfNotStale(current, candidateId, fieldKey, restoreSnapshot, 'envelope'),
                ),
              )
              syncWarningAfterResolution()
            }
          }
          if (pendingEnvelopesRef.current.has(candidateId)) {
            await flushPendingEnvelopeCandidate(candidateId)
          }
          return true
        }

        return true
        } finally {
          if (initialPendingDiscardSeq !== null) {
            removePendingDiscardSeq(
              queryClient,
              initialDiscardSessionId,
              candidateId,
              fieldKey,
              initialPendingDiscardSeq,
            )
          }
        }
      })
      trackSave(runDiscard)
      return runDiscard
    },
    [
      clearFieldRejected,
      commitWorkspace,
      flushPendingCandidate,
      flushPendingEnvelopeCandidate,
      queryClient,
      reapplyUnsavedChangesToWorkspace,
      reconcileAuthoritativeWorkspace,
      setWarningTracked,
      syncQueueAndConflictState,
      syncWarningAfterResolution,
      trackSave,
    ],
  )

  const getFieldConflict = useCallback(
    (candidateId: string, fieldKey: string): AutosaveFieldConflict | null =>
      fieldConflicts.find(
        (conflict) => conflict.candidateId === candidateId && conflict.fieldKey === fieldKey,
      ) ?? null,
    [fieldConflicts],
  )

  const hasConflictsNow = useCallback(() => hasAnyConflicts(), [hasAnyConflicts])

  const wasFieldRejected = useCallback(
    (candidateId: string, fieldKey: string): boolean =>
      rejectedFieldsRef.current.get(candidateId)?.has(fieldKey) ?? false,
    [],
  )

  const isFieldPendingOrConflicted = useCallback(
    (candidateId: string, fieldKey: string): boolean => {
      if (conflictedDraftsRef.current.get(candidateId)?.fields.has(fieldKey)) {
        return true
      }
      if (conflictedEnvelopesRef.current.get(candidateId)?.fields.has(fieldKey)) {
        return true
      }
      if (pendingDraftsRef.current.get(candidateId)?.fieldChanges.has(fieldKey)) {
        return true
      }
      const pendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
      if (pendingEnvelope) {
        for (const patch of pendingEnvelope.fieldPatches.values()) {
          if (patch.fieldKey === fieldKey) {
            return true
          }
        }
      }
      return false
    },
    [],
  )

  const ensureSessionInProgress = useCallback(async (): Promise<boolean> => {
    if (isResetMount(queryClient, mountIdRef.current)) {
      return false
    }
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
        if (isResetMount(queryClient, mountIdRef.current)) {
          return false
        }
        sessionStatusRef.current = response.session.status
        if (mountedRef.current) {
          commitWorkspace((currentWorkspace) =>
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
          setWarningTracked('Unable to mark this session as in progress yet.')
        }

        return false
      })
      .finally(() => {
        inProgressRequestRef.current = null
      })

    return inProgressRequestRef.current
  }, [commitWorkspace, queryClient, session.session_id, session.status, setWarningTracked])

  const pauseSession = useCallback(
    async (options?: FlushOptions): Promise<boolean> => {
      if (isResetMount(queryClient, mountIdRef.current)) {
        return true
      }
      if (pauseInFlightRef.current) {
        return true
      }

      pauseInFlightRef.current = true

      try {
        if (sessionStatusRef.current !== 'in_progress' && inProgressRequestRef.current) {
          const advancedToInProgress = await inProgressRequestRef.current
          if (!advancedToInProgress || isResetMount(queryClient, mountIdRef.current)) {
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
        if (isResetMount(queryClient, mountIdRef.current)) {
          return true
        }

        if (options?.updateState !== false && mountedRef.current) {
          commitWorkspace((currentWorkspace) =>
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
          setWarningTracked('Unable to pause this session before leaving.')
        }

        return false
      } finally {
        pauseInFlightRef.current = false
      }
    },
    [commitWorkspace, queryClient, setWarningTracked, workspace.session.session_id],
  )

  const scheduleAutosaveInternal = useCallback(
    (candidateId: string, isContinuation: boolean) => {
      const hasNonConflictedWork =
        (pendingDraftsRef.current.get(candidateId)?.fieldChanges.size ?? 0) > 0
        || (pendingEnvelopesRef.current.get(candidateId)?.fieldPatches.size ?? 0) > 0
      if (!hasNonConflictedWork) {
        return
      }
      if (!isContinuation) {
        autoDebounceAttemptedRef.current.clear()
      }
      clearTimer()
      scheduledCandidateIdRef.current = candidateId
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null
        scheduledCandidateIdRef.current = null
        autoDebounceAttemptedRef.current.add(candidateId)
        void flushPendingChanges(candidateId).then(() => {
          if (!mountedRef.current || timerRef.current !== null) {
            return
          }
          const remainingCandidates = Array.from(
            new Set([
              ...pendingDraftsRef.current.keys(),
              ...pendingEnvelopesRef.current.keys(),
            ]),
          )
          const nextCandidateId = remainingCandidates.find(
            (cid) => !autoDebounceAttemptedRef.current.has(cid),
          )
          if (nextCandidateId) {
            scheduleAutosaveInternal(nextCandidateId, true)
          }
        })
      }, debounceMs)
    },
    [clearTimer, debounceMs, flushPendingChanges],
  )

  const scheduleAutosave = useCallback(
    (candidateId: string) => {
      scheduleAutosaveInternal(candidateId, false)
    },
    [scheduleAutosaveInternal],
  )

  const queueFieldChanges = useCallback(
    (fieldChanges: CurationDraftFieldChange[]) => {
      if (!activeCandidate || fieldChanges.length === 0) {
        return
      }

      void ensureSessionInProgress()
      if (!hasAnyConflicts()) {
        setWarningTracked(null)
      }
      const candidateId = activeCandidate.candidate_id
      for (const fieldChange of fieldChanges) {
        clearFieldRejected(candidateId, fieldChange.field_key)
      }
      commitWorkspace((currentWorkspace) =>
        applyDraftFieldChangesToWorkspace(
          currentWorkspace,
          candidateId,
          fieldChanges,
        ),
      )

      const projectionRef = activeCandidate.projection_ref

      if (hasEnvelopeProjection(activeCandidate) && projectionRef) {
        const existingPendingEnvelope = pendingEnvelopesRef.current.get(candidateId)
        const inFlightEnvelope = inFlightEnvelopesRef.current.get(candidateId)
        const existingConflict = conflictedEnvelopesRef.current.get(candidateId)
        const knownEnvelopeRevision =
          envelopeRevisionsRef.current.get(projectionRef.envelope_id)
          ?? projectionRef.envelope_revision
        const expectedRevision =
          existingPendingEnvelope?.expectedRevision
          ?? inFlightEnvelope?.expectedRevision
          ?? knownEnvelopeRevision

        const nonConflictedPatches: PendingEnvelopeFieldPatch[] = []
        let updatedConflict = false

        for (const fieldChange of fieldChanges) {
          const editSeq = allocateEditSeq()
          const conflictEntry = existingConflict?.fields.get(fieldChange.field_key)
          if (conflictEntry && existingConflict) {
            const field = findCandidateField(activeCandidate, fieldChange.field_key)
            const nextValue = resolveChangeLocalValue(
              fieldChange,
              field?.seed_value ?? conflictEntry.serverSeedValue,
            )
            existingConflict.fields.set(fieldChange.field_key, {
              ...conflictEntry,
              editSeq,
              patch: {
                ...conflictEntry.patch,
                value: nextValue,
                confirmUnresolved: fieldChange.confirm_unresolved,
                editSeq,
              },
            })
            updatedConflict = true
            continue
          }

          const builtPatch = buildEnvelopeFieldPatch({
            candidate: activeCandidate,
            fieldChange,
            expectedRevision,
          })
          if (builtPatch) {
            const precondition = {
              kind: 'envelope' as const,
              envelopeId: projectionRef.envelope_id,
              revision: expectedRevision,
            }
            const recordedBaseline = getAuthoritativeFieldBaseline(
              queryClient,
              session.session_id,
              candidateId,
              fieldChange.field_key,
              precondition,
            )
            let inFlightBaseline: { found: true; value: unknown } | { found: false } = { found: false }
            if (!recordedBaseline.found && inFlightEnvelope) {
              for (const inFlightPatch of inFlightEnvelope.fieldPatches.values()) {
                if (
                  inFlightPatch.fieldKey === fieldChange.field_key
                  && inFlightPatch.envelopeId === projectionRef.envelope_id
                  && inFlightPatch.expectedRevision === expectedRevision
                ) {
                  inFlightBaseline = { found: true, value: inFlightPatch.before ?? null }
                  break
                }
              }
            }
            const authoritativeBefore = recordedBaseline.found
              ? recordedBaseline.value
              : inFlightBaseline.found
                ? inFlightBaseline.value
                : (builtPatch.before ?? null)
            recordAuthoritativeFieldBaseline(
              queryClient,
              session.session_id,
              candidateId,
              fieldChange.field_key,
              precondition,
              authoritativeBefore,
              editSeq,
            )
            nonConflictedPatches.push({
              ...builtPatch,
              before: authoritativeBefore,
              editSeq,
            })
          }
        }

        if (nonConflictedPatches.length > 0) {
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
            mergePendingEnvelopePatches(nextPendingEnvelope, nonConflictedPatches),
          )
        }

        if (updatedConflict || nonConflictedPatches.length > 0) {
          syncQueueAndConflictState()
        }
        if (nonConflictedPatches.length > 0) {
          scheduleAutosave(candidateId)
        }
        return
      }

      const existingPendingDraft = pendingDraftsRef.current.get(candidateId)
      const inFlightDraft = inFlightDraftsRef.current.get(candidateId)
      const existingConflict = conflictedDraftsRef.current.get(candidateId)
      const knownDraftVersion =
        draftVersionsRef.current.get(candidateId) ?? activeCandidate.draft.version

      const targetExpectedVersion =
        existingPendingDraft?.expectedVersion
        ?? inFlightDraft?.expectedVersion
        ?? knownDraftVersion

      const nonConflictedChanges: CurationDraftFieldChange[] = []
      const beforeValues = new Map<string, unknown>()
      const editSeqs = new Map<string, number>()
      let updatedConflict = false

      for (const fieldChange of fieldChanges) {
        const editSeq = allocateEditSeq()
        const conflictEntry = existingConflict?.fields.get(fieldChange.field_key)
        if (conflictEntry && existingConflict) {
          existingConflict.fields.set(fieldChange.field_key, {
            ...conflictEntry,
            change: fieldChange,
            editSeq,
          })
          updatedConflict = true
          continue
        }

        nonConflictedChanges.push(fieldChange)
        editSeqs.set(fieldChange.field_key, editSeq)
        if (!existingPendingDraft?.beforeValues.has(fieldChange.field_key)) {
          const precondition = { kind: 'draft' as const, version: targetExpectedVersion }
          const recordedBaseline = getAuthoritativeFieldBaseline(
            queryClient,
            session.session_id,
            candidateId,
            fieldChange.field_key,
            precondition,
          )
          const hasMatchingInFlightBaseline = Boolean(
            !recordedBaseline.found
            && inFlightDraft
            && inFlightDraft.beforeValues.has(fieldChange.field_key)
            && (inFlightDraft.fieldExpectedVersions?.get(fieldChange.field_key) ?? inFlightDraft.expectedVersion)
              === targetExpectedVersion,
          )
          const field = findCandidateField(activeCandidate, fieldChange.field_key)
          const authoritativeBefore = recordedBaseline.found
            ? recordedBaseline.value
            : hasMatchingInFlightBaseline
              ? (inFlightDraft!.beforeValues.get(fieldChange.field_key) ?? null)
              : (field?.value ?? null)
          recordAuthoritativeFieldBaseline(
            queryClient,
            session.session_id,
            candidateId,
            fieldChange.field_key,
            precondition,
            authoritativeBefore,
            editSeq,
          )
          beforeValues.set(fieldChange.field_key, authoritativeBefore)
        }
      }

      if (nonConflictedChanges.length > 0) {
        const nextPendingDraft = existingPendingDraft ?? {
          sessionId: session.session_id,
          candidateId,
          draftId: activeCandidate.draft.draft_id,
          expectedVersion: inFlightDraft?.expectedVersion ?? knownDraftVersion,
          fieldChanges: new Map<string, CurationDraftFieldChange>(),
          beforeValues: new Map<string, unknown>(),
          editSeqs: new Map<string, number>(),
        }

        upsertPendingDraft(
          pendingDraftsRef.current,
          mergePendingFieldChanges(nextPendingDraft, nonConflictedChanges, beforeValues, editSeqs),
        )
      }

      if (updatedConflict || nonConflictedChanges.length > 0) {
        syncQueueAndConflictState()
      }
      if (nonConflictedChanges.length > 0) {
        scheduleAutosave(candidateId)
      }
    },
    [
      activeCandidate,
      clearFieldRejected,
      commitWorkspace,
      ensureSessionInProgress,
      hasAnyConflicts,
      queryClient,
      scheduleAutosave,
      session.session_id,
      setWarningTracked,
      syncQueueAndConflictState,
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
    if (isResetMount(queryClient, mountIdRef.current)) {
      return latestWorkspaceRef.current
    }
    const authoritativeWorkspace = await readWorkspace(sessionId)
    if (isResetMount(queryClient, mountIdRef.current)) {
      return latestWorkspaceRef.current
    }
    if (
      wouldRegressWorkspace(
        authoritativeWorkspace,
        latestWorkspaceRef.current,
        draftVersionsRef.current,
        envelopeRevisionsRef.current,
        queryClient,
      )
    ) {
      return latestWorkspaceRef.current
    }
    reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
      fromAuthoritativeFetch: true,
    })
    syncQueueAndConflictState()
    const refreshedWorkspace = reapplyUnsavedChangesToWorkspace(authoritativeWorkspace)
    if (mountedRef.current) {
      commitWorkspace(refreshedWorkspace)
    }
    return refreshedWorkspace
  }, [
    commitWorkspace,
    queryClient,
    reapplyUnsavedChangesToWorkspace,
    reconcileAuthoritativeWorkspace,
    syncQueueAndConflictState,
  ])

  const submitEnvelopeEdit = useCallback(
    async (candidateId: string, edit: EnvelopeFieldEdit): Promise<void> => {
      if (!(await flushAllPendingChanges())) {
        throw new Error(
          hasAnyConflicts()
            ? 'Resolve the conflicting edits before applying this change.'
            : 'Save or discard the pending edits of this record first, then try again.',
        )
      }
      const candidate = workspace.candidates.find((item) => item.candidate_id === candidateId)
      const projectionRef = candidate?.projection_ref
      if (!projectionRef) {
        throw new Error(`Candidate '${candidateId}' has no envelope projection to edit`)
      }

      const submission = (saveSequenceRef.current ?? Promise.resolve(true)).then(async () => {
        if (isResetMount(queryClient, mountIdRef.current)) {
          return
        }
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
          if (isResetMount(queryClient, mountIdRef.current)) {
            return
          }
          envelopeRevisionsRef.current.set(response.envelope_id, response.envelope_revision)
          if (mountedRef.current) {
            applySavedEnvelopePatch(response)
            setWarningTracked(null)
          }
          // An accepted edit also resolves findings on the value and can reach
          // other objects (a value followed from a linked object): reload the
          // workspace so every row and its warnings read the new revision. The
          // edit is saved either way, so a failed reload is only a warning.
          try {
            await refreshWorkspace(session.session_id)
          } catch {
            if (mountedRef.current && !isResetMount(queryClient, mountIdRef.current)) {
              setWarningTracked(
                'Your change was saved, but the latest review could not be loaded. Reload the page to see it.',
              )
            }
          }
        } catch (error) {
          if (isResetMount(queryClient, mountIdRef.current)) {
            return
          }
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
    [
      applySavedEnvelopePatch,
      flushAllPendingChanges,
      hasAnyConflicts,
      queryClient,
      refreshWorkspace,
      session.session_id,
      setWarningTracked,
      trackSave,
      workspace.candidates,
    ],
  )

  const clearWarning = useCallback(() => {
    nonConflictWarningRef.current = null
    setWarningTracked(null)
  }, [setWarningTracked])

  useEffect(() => {
    flushAllPendingChangesRef.current = flushAllPendingChanges
  }, [flushAllPendingChanges])

  useEffect(() => {
    scheduleAutosaveRef.current = scheduleAutosave
    if (pendingAutoScheduleCandidateIdsRef.current.length > 0) {
      const queued = pendingAutoScheduleCandidateIdsRef.current
      pendingAutoScheduleCandidateIdsRef.current = []
      const firstPending = queued.find(
        (cid) =>
          (pendingDraftsRef.current.get(cid)?.fieldChanges.size ?? 0) > 0
          || (pendingEnvelopesRef.current.get(cid)?.fieldPatches.size ?? 0) > 0,
      )
      if (firstPending) {
        scheduleAutosave(firstPending)
      }
    }
  }, [scheduleAutosave])

  // Register this live mount as the authoritative session-level conflict owner
  // so any superseded unmounted hook delivers late 409 conflicts, resolutions,
  // or refreshes here instead of running stale retries or losing live conflict protection.
  useEffect(() => {
    const hub = getOrCreateSessionHub(queryClient, session.session_id)
    const currentMountId = mountIdRef.current
    hub.activeOwnerId = currentMountId
    hub.workspaceCacheRemoved = false

    const getActiveDraftFieldSeq = (candidateId: string, fieldKey: string): number =>
      Math.max(
        pendingDraftsRef.current.get(candidateId)?.editSeqs?.get(fieldKey) ?? 0,
        inFlightDraftsRef.current.get(candidateId)?.editSeqs?.get(fieldKey) ?? 0,
      )

    const getActiveEnvelopeFieldSeq = (candidateId: string, fieldKey: string): number => {
      let maxSeq = 0
      const pending = pendingEnvelopesRef.current.get(candidateId)
      if (pending) {
        for (const patch of pending.fieldPatches.values()) {
          if (patch.fieldKey === fieldKey && patch.editSeq !== undefined) {
            maxSeq = Math.max(maxSeq, patch.editSeq)
          }
        }
      }
      const inFlight = inFlightEnvelopesRef.current.get(candidateId)
      if (inFlight) {
        for (const patch of inFlight.fieldPatches.values()) {
          if (patch.fieldKey === fieldKey && patch.editSeq !== undefined) {
            maxSeq = Math.max(maxSeq, patch.editSeq)
          }
        }
      }
      return maxSeq
    }

    const mergeIncomingDraftConflict = (
      candidateId: string,
      incoming: ConflictedDraftAutosave,
    ): boolean => {
      const existing = conflictedDraftsRef.current.get(candidateId)
      const mergedFields = new Map(existing?.fields ?? [])
      let mutated = false
      for (const [fieldKey, entry] of incoming.fields.entries()) {
        const resolvedSeq = getResolvedFieldSeq(queryClient, incoming.sessionId, candidateId, fieldKey)
        const activeSeq = getActiveDraftFieldSeq(candidateId, fieldKey)
        if (entry.editSeq <= resolvedSeq) {
          continue
        }
        const pending = pendingDraftsRef.current.get(candidateId)
        const hasPendingField = Boolean(pending && pending.fieldChanges.has(fieldKey))
        const pendingSeq = hasPendingField ? pending?.editSeqs?.get(fieldKey) : undefined
        const pendingVersion = hasPendingField
          ? (pending?.fieldExpectedVersions?.get(fieldKey) ?? pending?.expectedVersion ?? null)
          : null
        const inFlight = inFlightDraftsRef.current.get(candidateId)
        const hasInFlightField = Boolean(inFlight && inFlight.fieldChanges.has(fieldKey))
        const inFlightSeq = hasInFlightField ? inFlight?.editSeqs?.get(fieldKey) : undefined
        const inFlightVersion = hasInFlightField
          ? (inFlight?.fieldExpectedVersions?.get(fieldKey) ?? inFlight?.expectedVersion ?? null)
          : null
        const newerPendingOnSameStalePrecondition = Boolean(
          hasPendingField
          && pendingSeq !== undefined
          && pendingSeq > entry.editSeq
          && entry.stagedExpectedVersion !== null
          && pendingVersion !== null
          && pendingVersion <= entry.stagedExpectedVersion,
        )
        const newerInFlightOnSameStalePrecondition = Boolean(
          hasInFlightField
          && inFlightSeq !== undefined
          && inFlightSeq > entry.editSeq
          && entry.stagedExpectedVersion !== null
          && inFlightVersion !== null
          && inFlightVersion <= entry.stagedExpectedVersion,
        )
        const newerActiveOnSameStalePrecondition =
          newerPendingOnSameStalePrecondition || newerInFlightOnSameStalePrecondition
        // Skip edits superseded by a strictly newer local edit on a fresher precondition,
        // while allowing a 409 for the exact same editSeq (inherited via remount) OR a newer
        // pending/in-flight edit still based on the same stale precondition to transfer into
        // held conflict state (retaining the newer local value and original authoritative baseline).
        if (entry.editSeq < activeSeq && !newerActiveOnSameStalePrecondition) {
          continue
        }
        const effectiveEditSeq = Math.max(
          entry.editSeq,
          newerInFlightOnSameStalePrecondition && inFlightSeq !== undefined ? inFlightSeq : 0,
          newerPendingOnSameStalePrecondition && pendingSeq !== undefined ? pendingSeq : 0,
        )
        const pendingMatchesStale = Boolean(
          pending
          && hasPendingField
          && (pendingSeq === undefined || pendingSeq <= entry.editSeq || newerPendingOnSameStalePrecondition),
        )
        const prunePendingField = (): boolean => {
          if (!pending || !pendingMatchesStale) {
            return false
          }
          const rc = new Map(pending.fieldChanges)
          const rb = new Map(pending.beforeValues)
          const rs = new Map(pending.editSeqs ?? [])
          const rv = new Map(pending.fieldExpectedVersions ?? [])
          rc.delete(fieldKey)
          rb.delete(fieldKey)
          rs.delete(fieldKey)
          rv.delete(fieldKey)
          upsertPendingDraft(pendingDraftsRef.current, {
            ...pending,
            fieldChanges: rc,
            beforeValues: rb,
            editSeqs: rs,
            fieldExpectedVersions: rv,
          })
          return true
        }
        const prior = mergedFields.get(fieldKey)
        if (prior && prior.editSeq > effectiveEditSeq) {
          if (prunePendingField()) {
            mutated = true
          }
          if (entry.requiresConfirmation && !prior.requiresConfirmation) {
            mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
            mutated = true
          }
          continue
        }
        if (
          prior
          && prior.editSeq === effectiveEditSeq
          && !prior.needsRefresh
          && entry.needsRefresh
        ) {
          // Never downgrade an already-reconciled decision-required conflict with a stale duplicate 409.
          if (prunePendingField()) {
            mutated = true
          }
          if (entry.requiresConfirmation && !prior.requiresConfirmation) {
            mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
            mutated = true
          }
          continue
        }
        let nextEntry: ConflictedDraftFieldEntry = {
          ...entry,
          change: { ...entry.change },
          requiresConfirmation: Boolean(prior?.requiresConfirmation) || entry.requiresConfirmation,
          forcedRequiresConfirmation:
            Boolean(prior?.forcedRequiresConfirmation) || Boolean(entry.forcedRequiresConfirmation),
        }
        // Adopt the newest stale-precondition local value (preserving entry.originalBefore!).
        if (newerInFlightOnSameStalePrecondition && inFlight && inFlightSeq !== undefined) {
          const inFlightChange = inFlight.fieldChanges.get(fieldKey)!
          if (inFlightSeq > nextEntry.editSeq) {
            nextEntry = {
              ...nextEntry,
              change: { ...inFlightChange },
              editSeq: inFlightSeq,
            }
          }
        }
        if (pending && pendingMatchesStale) {
          if (newerPendingOnSameStalePrecondition && pendingSeq !== undefined && pendingSeq > nextEntry.editSeq) {
            const newerChange = pending.fieldChanges.get(fieldKey)!
            nextEntry = {
              ...nextEntry,
              change: { ...newerChange },
              editSeq: pendingSeq,
            }
          }
          prunePendingField()
        }
        mergedFields.set(fieldKey, nextEntry)
        mutated = true
      }
      if (!mutated) {
        return false
      }
      conflictedDraftsRef.current.set(candidateId, {
        ...(existing ?? incoming),
        fields: mergedFields,
      })
      return true
    }

    const mergeIncomingEnvelopeConflict = (
      candidateId: string,
      incoming: ConflictedEnvelopeAutosave,
    ): boolean => {
      const existing = conflictedEnvelopesRef.current.get(candidateId)
      const mergedFields = new Map(existing?.fields ?? [])
      let mutated = false
      for (const [fieldKey, entry] of incoming.fields.entries()) {
        const resolvedSeq = getResolvedFieldSeq(queryClient, incoming.sessionId, candidateId, fieldKey)
        const activeSeq = getActiveEnvelopeFieldSeq(candidateId, fieldKey)
        if (entry.editSeq <= resolvedSeq) {
          continue
        }
        const pending = pendingEnvelopesRef.current.get(candidateId)
        let matchingNewerStalePatch: PendingEnvelopeFieldPatch | null = null
        if (pending) {
          for (const patch of pending.fieldPatches.values()) {
            if (
              patch.fieldKey === fieldKey
              && patch.editSeq !== undefined
              && patch.editSeq > entry.editSeq
              && patch.envelopeId === entry.patch.envelopeId
              && patch.expectedRevision <= entry.stagedExpectedRevision
            ) {
              matchingNewerStalePatch = patch
              break
            }
          }
        }
        const inFlight = inFlightEnvelopesRef.current.get(candidateId)
        let matchingNewerInFlightStalePatch: PendingEnvelopeFieldPatch | null = null
        if (inFlight) {
          for (const patch of inFlight.fieldPatches.values()) {
            if (
              patch.fieldKey === fieldKey
              && patch.editSeq !== undefined
              && patch.editSeq > entry.editSeq
              && patch.envelopeId === entry.patch.envelopeId
              && patch.expectedRevision <= entry.stagedExpectedRevision
            ) {
              matchingNewerInFlightStalePatch = patch
              break
            }
          }
        }
        const newerActiveOnSameStalePrecondition = Boolean(
          matchingNewerStalePatch || matchingNewerInFlightStalePatch,
        )
        if (entry.editSeq < activeSeq && !newerActiveOnSameStalePrecondition) {
          continue
        }
        const effectiveEditSeq = Math.max(
          entry.editSeq,
          matchingNewerInFlightStalePatch?.editSeq ?? 0,
          matchingNewerStalePatch?.editSeq ?? 0,
        )
        const prunePendingPatches = (): boolean => {
          if (!pending) {
            return false
          }
          let removed = false
          const remainingPatches = new Map<string, PendingEnvelopeFieldPatch>()
          for (const [path, patch] of pending.fieldPatches.entries()) {
            const isStaleMatch =
              patch.fieldKey === fieldKey
              && (
                patch.editSeq === undefined
                || patch.editSeq <= entry.editSeq
                || (
                  patch.envelopeId === entry.patch.envelopeId
                  && patch.expectedRevision <= entry.stagedExpectedRevision
                )
              )
            if (isStaleMatch) {
              removed = true
              continue
            }
            remainingPatches.set(path, patch)
          }
          if (removed) {
            upsertPendingEnvelope(pendingEnvelopesRef.current, {
              ...pending,
              fieldPatches: remainingPatches,
            })
          }
          return removed
        }
        const prior = mergedFields.get(fieldKey)
        if (prior && prior.editSeq > effectiveEditSeq) {
          if (prunePendingPatches()) {
            mutated = true
          }
          if (entry.requiresConfirmation && !prior.requiresConfirmation) {
            mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
            mutated = true
          }
          continue
        }
        if (
          prior
          && prior.editSeq === effectiveEditSeq
          && !prior.needsRefresh
          && entry.needsRefresh
        ) {
          if (prunePendingPatches()) {
            mutated = true
          }
          if (entry.requiresConfirmation && !prior.requiresConfirmation) {
            mergedFields.set(fieldKey, { ...prior, requiresConfirmation: true })
            mutated = true
          }
          continue
        }
        let nextEntry: ConflictedEnvelopeFieldEntry = {
          ...entry,
          patch: { ...entry.patch },
          requiresConfirmation: Boolean(prior?.requiresConfirmation) || entry.requiresConfirmation,
          forcedRequiresConfirmation:
            Boolean(prior?.forcedRequiresConfirmation) || Boolean(entry.forcedRequiresConfirmation),
        }
        if (
          matchingNewerInFlightStalePatch
          && matchingNewerInFlightStalePatch.editSeq !== undefined
          && matchingNewerInFlightStalePatch.editSeq > nextEntry.editSeq
        ) {
          nextEntry = {
            ...nextEntry,
            fieldPath: matchingNewerInFlightStalePatch.fieldPath,
            patch: { ...matchingNewerInFlightStalePatch, before: nextEntry.originalBefore },
            editSeq: matchingNewerInFlightStalePatch.editSeq,
          }
        }
        if (
          matchingNewerStalePatch
          && matchingNewerStalePatch.editSeq !== undefined
          && matchingNewerStalePatch.editSeq > nextEntry.editSeq
        ) {
          nextEntry = {
            ...nextEntry,
            fieldPath: matchingNewerStalePatch.fieldPath,
            patch: { ...matchingNewerStalePatch, before: nextEntry.originalBefore },
            editSeq: matchingNewerStalePatch.editSeq,
          }
        }
        prunePendingPatches()
        mergedFields.set(fieldKey, nextEntry)
        mutated = true
      }
      if (!mutated) {
        return false
      }
      conflictedEnvelopesRef.current.set(candidateId, {
        ...(existing ?? incoming),
        fields: mergedFields,
      })
      return true
    }

    const mergeIncomingPendingDraft = (
      candidateId: string,
      incoming: PendingDraftAutosave,
    ): { mutated: boolean; isolatedConflict: boolean } => {
      const existing = pendingDraftsRef.current.get(candidateId)
      const incomingChanges: CurationDraftFieldChange[] = []
      const incomingBefore = new Map<string, unknown>()
      const incomingSeqs = new Map<string, number>()
      const incomingFieldVersions = new Map<string, number | null>()
      for (const [fieldKey, change] of incoming.fieldChanges.entries()) {
        const incomingSeq = incoming.editSeqs?.get(fieldKey) ?? 0
        const resolvedSeq = getResolvedFieldSeq(queryClient, incoming.sessionId, candidateId, fieldKey)
        const activeSeq = getActiveDraftFieldSeq(candidateId, fieldKey)
        const conflictSeq = conflictedDraftsRef.current.get(candidateId)?.fields.get(fieldKey)?.editSeq ?? 0
        if (incomingSeq > 0 && incomingSeq <= Math.max(resolvedSeq, activeSeq, conflictSeq)) {
          continue
        }
        incomingChanges.push({ ...change })
        if (incoming.beforeValues.has(fieldKey)) {
          incomingBefore.set(fieldKey, incoming.beforeValues.get(fieldKey))
        }
        if (incomingSeq > 0) {
          incomingSeqs.set(fieldKey, incomingSeq)
        }
        incomingFieldVersions.set(
          fieldKey,
          incoming.fieldExpectedVersions?.get(fieldKey) ?? incoming.expectedVersion,
        )
      }
      if (incomingChanges.length === 0) {
        return { mutated: false, isolatedConflict: false }
      }

      const currentCandidate = latestWorkspaceRef.current.candidates.find(
        (candidate) => candidate.candidate_id === candidateId,
      )
      const currentCandidateVersion = currentCandidate?.draft.version ?? null
      const candidateAdvanced = Boolean(
        currentCandidate
        && currentCandidateVersion !== null
        && incoming.expectedVersion !== null
        && currentCandidateVersion > incoming.expectedVersion,
      )

      // If this receiving owner already holds a newer untouched authoritative snapshot,
      // reconcile each incoming field against that snapshot BEFORE mutating queues or
      // calling reapplyUnsavedChangesToWorkspace so we neither inherit a newer sibling's
      // expectedVersion unchecked nor treat optimistic values as serverValue.
      if (candidateAdvanced && currentCandidate) {
        const verifiedChanges: CurationDraftFieldChange[] = []
        const verifiedBefore = new Map<string, unknown>()
        const verifiedSeqs = new Map<string, number>()
        const verifiedVersions = new Map<string, number | null>()
        const existingConflict = conflictedDraftsRef.current.get(candidateId)
        const mergedConflictFields = new Map(existingConflict?.fields ?? [])
        let isolatedConflict = false

        for (const change of incomingChanges) {
          const fieldKey = change.field_key
          const queuedBefore = incomingBefore.get(fieldKey) ?? null
          const queuedSeq = incomingSeqs.get(fieldKey) ?? allocateEditSeq()
          const fieldExpectedVersion =
            incomingFieldVersions.get(fieldKey) ?? incoming.expectedVersion
          if (
            fieldExpectedVersion === currentCandidateVersion
            || (
              fieldExpectedVersion !== null
              && currentCandidateVersion !== null
              && currentCandidateVersion < fieldExpectedVersion
            )
          ) {
            verifiedChanges.push(change)
            verifiedBefore.set(fieldKey, queuedBefore)
            verifiedSeqs.set(fieldKey, queuedSeq)
            verifiedVersions.set(fieldKey, fieldExpectedVersion)
            continue
          }
          const authoritativeField = findCandidateField(currentCandidate, fieldKey)
          if (!authoritativeField) {
            mergedConflictFields.set(fieldKey, {
              fieldKey,
              change,
              originalBefore: queuedBefore,
              serverValue: null,
              serverSeedValue: null,
              serverDirty: false,
              serverStaleValidation: false,
              needsRefresh: true,
              requiresConfirmation: true,
              stagedExpectedVersion: fieldExpectedVersion,
              decisionToken: allocateDecisionToken(),
              editSeq: queuedSeq,
            })
            isolatedConflict = true
            continue
          }
          const serverValue = authoritativeField.value ?? null
          if (!areDraftFieldValuesEqual(serverValue, queuedBefore)) {
            mergedConflictFields.set(fieldKey, {
              fieldKey,
              change,
              originalBefore: queuedBefore,
              serverValue,
              serverSeedValue: authoritativeField.seed_value ?? null,
              serverDirty: authoritativeField.dirty,
              serverStaleValidation: authoritativeField.stale_validation,
              needsRefresh: false,
              requiresConfirmation: true,
              stagedExpectedVersion: currentCandidateVersion,
              decisionToken: allocateDecisionToken(),
              editSeq: queuedSeq,
            })
            isolatedConflict = true
          } else {
            verifiedChanges.push(change)
            verifiedBefore.set(fieldKey, serverValue)
            verifiedSeqs.set(fieldKey, queuedSeq)
            verifiedVersions.set(fieldKey, currentCandidateVersion)
          }
        }

        if (isolatedConflict) {
          conflictedDraftsRef.current.set(candidateId, {
            sessionId: incoming.sessionId,
            candidateId,
            draftId: currentCandidate.draft.draft_id,
            expectedVersion: currentCandidateVersion,
            fields: mergedConflictFields,
          })
        }
        if (verifiedChanges.length > 0) {
          const targetExpectedVersion =
            existing && existing.expectedVersion !== null && currentCandidateVersion !== null
              ? Math.min(existing.expectedVersion, currentCandidateVersion)
              : (existing?.expectedVersion ?? currentCandidateVersion)
          upsertPendingDraft(
            pendingDraftsRef.current,
            mergePendingFieldChanges(
              existing
                ? { ...existing, expectedVersion: targetExpectedVersion }
                : {
                    sessionId: incoming.sessionId,
                    candidateId,
                    draftId: currentCandidate.draft.draft_id,
                    expectedVersion: currentCandidateVersion,
                    fieldChanges: new Map<string, CurationDraftFieldChange>(),
                    beforeValues: new Map<string, unknown>(),
                    editSeqs: new Map<string, number>(),
                    fieldExpectedVersions: new Map<string, number | null>(),
                  },
              verifiedChanges,
              verifiedBefore,
              verifiedSeqs,
              verifiedVersions,
            ),
          )
        }
        return { mutated: isolatedConflict || verifiedChanges.length > 0, isolatedConflict }
      }

      // Never allow an older incoming edit to inherit a newer existing queue's expectedVersion
      // when we don't have a newer authoritative workspace snapshot to reconcile against.
      if (
        existing
        && existing.expectedVersion !== null
        && incoming.expectedVersion !== null
        && incoming.expectedVersion < existing.expectedVersion
      ) {
        const existingConflict = conflictedDraftsRef.current.get(candidateId)
        const mergedConflictFields = new Map(existingConflict?.fields ?? [])
        for (const change of incomingChanges) {
          const fieldKey = change.field_key
          const queuedBefore = incomingBefore.get(fieldKey) ?? null
          const queuedSeq = incomingSeqs.get(fieldKey) ?? allocateEditSeq()
          const currentField = currentCandidate
            ? findCandidateField(currentCandidate, fieldKey)
            : null
          mergedConflictFields.set(fieldKey, {
            fieldKey,
            change,
            originalBefore: queuedBefore,
            serverValue: null,
            serverSeedValue: currentField?.seed_value ?? null,
            serverDirty: false,
            serverStaleValidation: false,
            needsRefresh: true,
            requiresConfirmation: false,
            stagedExpectedVersion: incoming.expectedVersion,
            decisionToken: allocateDecisionToken(),
            editSeq: queuedSeq,
          })
        }
        conflictedDraftsRef.current.set(candidateId, {
          sessionId: incoming.sessionId,
          candidateId,
          draftId: existingConflict?.draftId ?? incoming.draftId,
          expectedVersion: existingConflict?.expectedVersion ?? incoming.expectedVersion,
          fields: mergedConflictFields,
        })
        return { mutated: true, isolatedConflict: true }
      }

      upsertPendingDraft(
        pendingDraftsRef.current,
        mergePendingFieldChanges(
          existing ?? {
            ...incoming,
            fieldChanges: new Map<string, CurationDraftFieldChange>(),
            beforeValues: new Map<string, unknown>(),
            editSeqs: new Map<string, number>(),
          },
          incomingChanges,
          incomingBefore,
          incomingSeqs,
        ),
      )
      return { mutated: true, isolatedConflict: false }
    }

    const mergeIncomingPendingEnvelope = (
      candidateId: string,
      incoming: PendingEnvelopeAutosave,
    ): { mutated: boolean; isolatedConflict: boolean } => {
      const existing = pendingEnvelopesRef.current.get(candidateId)
      const incomingPatches: PendingEnvelopeFieldPatch[] = []
      for (const patch of incoming.fieldPatches.values()) {
        const incomingSeq = patch.editSeq ?? 0
        const resolvedSeq = getResolvedFieldSeq(
          queryClient,
          incoming.sessionId,
          candidateId,
          patch.fieldKey,
        )
        const rejectedSeq = getRejectedPendingFieldSeq(
          queryClient,
          incoming.sessionId,
          candidateId,
          patch.fieldKey,
        )
        const activeSeq = getActiveEnvelopeFieldSeq(candidateId, patch.fieldKey)
        const conflictSeq =
          conflictedEnvelopesRef.current.get(candidateId)?.fields.get(patch.fieldKey)?.editSeq ?? 0
        if (
          incomingSeq > 0
          && incomingSeq <= Math.max(resolvedSeq, rejectedSeq, activeSeq, conflictSeq)
        ) {
          continue
        }
        incomingPatches.push({ ...patch })
      }
      if (incomingPatches.length === 0) {
        return { mutated: false, isolatedConflict: false }
      }

      const currentCandidate = latestWorkspaceRef.current.candidates.find(
        (candidate) => candidate.candidate_id === candidateId,
      )
      const projectionRef = currentCandidate?.projection_ref
      const projectionAdvanced = Boolean(
        currentCandidate
        && projectionRef
        && (
          projectionRef.envelope_id !== incoming.envelopeId
          || projectionRef.object_id !== incoming.objectId
          || projectionRef.envelope_revision > incoming.expectedRevision
        ),
      )

      if (projectionAdvanced && currentCandidate && projectionRef) {
        const verifiedPatches: PendingEnvelopeFieldPatch[] = []
        const existingConflict = conflictedEnvelopesRef.current.get(candidateId)
        const mergedConflictFields = new Map(existingConflict?.fields ?? [])
        let isolatedConflict = false

        for (const patch of incomingPatches) {
          const patchSeq = patch.editSeq ?? allocateEditSeq()
          if (
            patch.envelopeId === projectionRef.envelope_id
            && patch.objectId === projectionRef.object_id
            && (
              patch.expectedRevision === projectionRef.envelope_revision
              || projectionRef.envelope_revision < patch.expectedRevision
            )
          ) {
            verifiedPatches.push(patch)
            continue
          }
          const authoritativeField = findCandidateField(currentCandidate, patch.fieldKey)
          if (!authoritativeField) {
            mergedConflictFields.set(patch.fieldKey, {
              fieldKey: patch.fieldKey,
              fieldPath: patch.fieldPath,
              patch: { ...patch, editSeq: patchSeq },
              originalBefore: patch.before ?? null,
              serverValue: null,
              serverSeedValue: null,
              serverDirty: false,
              serverStaleValidation: false,
              needsRefresh: true,
              requiresConfirmation: true,
              stagedExpectedRevision: incoming.expectedRevision,
              decisionToken: allocateDecisionToken(),
              editSeq: patchSeq,
            })
            isolatedConflict = true
            continue
          }
          const fieldPath = resolveEnvelopeFieldPath(authoritativeField)
          const serverValue = authoritativeField.value ?? null
          const rebasedPatch: PendingEnvelopeFieldPatch = {
            ...patch,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            fieldPath,
            expectedRevision: projectionRef.envelope_revision,
            before: serverValue,
            editSeq: patchSeq,
          }
          if (!areDraftFieldValuesEqual(serverValue, patch.before ?? null)) {
            mergedConflictFields.set(patch.fieldKey, {
              fieldKey: patch.fieldKey,
              fieldPath,
              patch: rebasedPatch,
              originalBefore: patch.before ?? null,
              serverValue,
              serverSeedValue: authoritativeField.seed_value ?? null,
              serverDirty: authoritativeField.dirty,
              serverStaleValidation: authoritativeField.stale_validation,
              needsRefresh: false,
              requiresConfirmation: true,
              stagedExpectedRevision: projectionRef.envelope_revision,
              decisionToken: allocateDecisionToken(),
              editSeq: patchSeq,
            })
            isolatedConflict = true
          } else {
            verifiedPatches.push(rebasedPatch)
          }
        }

        if (isolatedConflict) {
          conflictedEnvelopesRef.current.set(candidateId, {
            sessionId: incoming.sessionId,
            candidateId,
            envelopeId: projectionRef.envelope_id,
            objectId: projectionRef.object_id,
            expectedRevision: projectionRef.envelope_revision,
            fields: mergedConflictFields,
          })
        }
        if (verifiedPatches.length > 0) {
          const targetRevision =
            existing
            && existing.envelopeId === projectionRef.envelope_id
            && existing.objectId === projectionRef.object_id
              ? Math.min(existing.expectedRevision, projectionRef.envelope_revision)
              : projectionRef.envelope_revision
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            mergePendingEnvelopePatches(
              existing
              && existing.envelopeId === projectionRef.envelope_id
              && existing.objectId === projectionRef.object_id
                ? updatePendingEnvelopeRevision(existing, targetRevision)
                : {
                    sessionId: incoming.sessionId,
                    candidateId,
                    envelopeId: projectionRef.envelope_id,
                    objectId: projectionRef.object_id,
                    expectedRevision: projectionRef.envelope_revision,
                    fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
                  },
              verifiedPatches,
            ),
          )
        }
        return { mutated: isolatedConflict || verifiedPatches.length > 0, isolatedConflict }
      }

      if (
        existing
        && (
          existing.envelopeId !== incoming.envelopeId
          || existing.objectId !== incoming.objectId
          || incoming.expectedRevision < existing.expectedRevision
        )
      ) {
        const existingConflict = conflictedEnvelopesRef.current.get(candidateId)
        const mergedConflictFields = new Map(existingConflict?.fields ?? [])
        for (const patch of incomingPatches) {
          const patchSeq = patch.editSeq ?? allocateEditSeq()
          const currentField = currentCandidate
            ? findCandidateField(currentCandidate, patch.fieldKey)
            : null
          mergedConflictFields.set(patch.fieldKey, {
            fieldKey: patch.fieldKey,
            fieldPath: patch.fieldPath,
            patch: { ...patch, editSeq: patchSeq },
            originalBefore: patch.before ?? null,
            serverValue: null,
            serverSeedValue: currentField?.seed_value ?? null,
            serverDirty: false,
            serverStaleValidation: false,
            needsRefresh: true,
            requiresConfirmation: false,
            stagedExpectedRevision: incoming.expectedRevision,
            decisionToken: allocateDecisionToken(),
            editSeq: patchSeq,
          })
        }
        conflictedEnvelopesRef.current.set(candidateId, {
          sessionId: incoming.sessionId,
          candidateId,
          envelopeId: existingConflict?.envelopeId ?? incoming.envelopeId,
          objectId: existingConflict?.objectId ?? incoming.objectId,
          expectedRevision: existingConflict?.expectedRevision ?? incoming.expectedRevision,
          fields: mergedConflictFields,
        })
        return { mutated: true, isolatedConflict: true }
      }

      upsertPendingEnvelope(
        pendingEnvelopesRef.current,
        mergePendingEnvelopePatches(
          existing ?? {
            ...incoming,
            fieldPatches: new Map<string, PendingEnvelopeFieldPatch>(),
          },
          incomingPatches,
        ),
      )
      return { mutated: true, isolatedConflict: false }
    }

    const applyPredecessorFieldResolution = (resolution: PredecessorFieldResolution) => {
      if (!mountedRef.current || activeSessionIdRef.current !== resolution.sessionId) {
        return
      }
      const { candidateId, fieldKey, persistenceKind, resolvedEditSeq } = resolution
      let priorServerSnapshot: FieldRestoreSnapshot | null = null
      let removedField = false
      if (persistenceKind === 'draft') {
        const conflict = conflictedDraftsRef.current.get(candidateId)
        const entry = conflict?.fields.get(fieldKey)
        const pending = pendingDraftsRef.current.get(candidateId)
        if (entry && !entry.needsRefresh) {
          priorServerSnapshot = {
            value: entry.serverValue,
            seedValue: entry.serverSeedValue,
            dirty: entry.serverDirty,
            staleValidation: entry.serverStaleValidation,
            version: entry.stagedExpectedVersion ?? conflict?.expectedVersion,
          }
        } else if (pending?.beforeValues.has(fieldKey)) {
          const beforeValue = pending.beforeValues.get(fieldKey) ?? null
          const currentCandidate = latestWorkspaceRef.current.candidates.find(
            (c) => c.candidate_id === candidateId,
          )
          const currentField = currentCandidate
            ? findCandidateField(currentCandidate, fieldKey)
            : null
          const seedValue = currentField?.seed_value ?? null
          priorServerSnapshot = {
            value: beforeValue,
            seedValue,
            dirty: !areDraftFieldValuesEqual(beforeValue, seedValue),
            staleValidation: false,
            version: pending.fieldExpectedVersions?.get(fieldKey) ?? pending.expectedVersion,
          }
        }
        if (conflict && entry && entry.editSeq <= resolvedEditSeq) {
          removedField = true
          const remaining = new Map(conflict.fields)
          remaining.delete(fieldKey)
          if (remaining.size === 0) {
            conflictedDraftsRef.current.delete(candidateId)
          } else {
            conflictedDraftsRef.current.set(candidateId, { ...conflict, fields: remaining })
          }
        }
        if (pending && pending.fieldChanges.has(fieldKey)) {
          const pendingSeq = pending.editSeqs?.get(fieldKey)
          if (pendingSeq === undefined || pendingSeq <= resolvedEditSeq) {
            removedField = true
            const rc = new Map(pending.fieldChanges)
            const rb = new Map(pending.beforeValues)
            const rs = new Map(pending.editSeqs ?? [])
            const rv = new Map(pending.fieldExpectedVersions ?? [])
            rc.delete(fieldKey)
            rb.delete(fieldKey)
            rs.delete(fieldKey)
            rv.delete(fieldKey)
            upsertPendingDraft(pendingDraftsRef.current, {
              ...pending,
              fieldChanges: rc,
              beforeValues: rb,
              editSeqs: rs,
              fieldExpectedVersions: rv,
            })
          }
        }
      } else {
        const conflict = conflictedEnvelopesRef.current.get(candidateId)
        const entry = conflict?.fields.get(fieldKey)
        const pending = pendingEnvelopesRef.current.get(candidateId)
        if (entry && !entry.needsRefresh) {
          priorServerSnapshot = {
            value: entry.serverValue,
            seedValue: entry.serverSeedValue,
            dirty: entry.serverDirty,
            staleValidation: entry.serverStaleValidation,
            envelopeId: conflict?.envelopeId,
            revision: entry.stagedExpectedRevision,
          }
        } else if (pending) {
          for (const patch of pending.fieldPatches.values()) {
            if (patch.fieldKey === fieldKey) {
              const beforeValue = patch.before ?? null
              const currentCandidate = latestWorkspaceRef.current.candidates.find(
                (c) => c.candidate_id === candidateId,
              )
              const currentField = currentCandidate
                ? findCandidateField(currentCandidate, fieldKey)
                : null
              const seedValue = currentField?.seed_value ?? null
              priorServerSnapshot = {
                value: beforeValue,
                seedValue,
                dirty: !areDraftFieldValuesEqual(beforeValue, seedValue),
                staleValidation: false,
                envelopeId: patch.envelopeId,
                revision: patch.expectedRevision,
              }
              break
            }
          }
        }
        if (conflict && entry && entry.editSeq <= resolvedEditSeq) {
          removedField = true
          const remaining = new Map(conflict.fields)
          remaining.delete(fieldKey)
          if (remaining.size === 0) {
            conflictedEnvelopesRef.current.delete(candidateId)
          } else {
            conflictedEnvelopesRef.current.set(candidateId, { ...conflict, fields: remaining })
          }
        }
        if (pending) {
          let removed = false
          const remainingPatches = new Map<string, PendingEnvelopeFieldPatch>()
          for (const [path, patch] of pending.fieldPatches.entries()) {
            if (
              patch.fieldKey === fieldKey
              && (patch.editSeq === undefined || patch.editSeq <= resolvedEditSeq)
            ) {
              removed = true
              continue
            }
            remainingPatches.set(path, patch)
          }
          if (removed) {
            removedField = true
            upsertPendingEnvelope(pendingEnvelopesRef.current, {
              ...pending,
              fieldPatches: remainingPatches,
            })
          }
        }
      }
      clearFieldRejected(candidateId, fieldKey)

      const restoreStaleRemovedField = () => {
        const rawSnapshot = pickFresherSnapshot(
          priorServerSnapshot,
          resolution.staleRestoreSnapshot ?? null,
          persistenceKind,
        )
        const hasNewerResolved =
          getResolvedFieldSeq(queryClient, resolution.sessionId, candidateId, fieldKey)
          > resolvedEditSeq
        if (
          (removedField || Boolean(resolution.staleRestoreSnapshot))
          && rawSnapshot
          && !hasNewerResolved
        ) {
          const cachedWorkspace = getCachedWorkspace(queryClient, resolution.sessionId)
          const snapshot =
            selectFreshFieldRestoreSnapshot(
              rawSnapshot,
              cachedWorkspace,
              candidateId,
              fieldKey,
              persistenceKind,
            ) ?? rawSnapshot
          commitWorkspace((current) =>
            reapplyUnsavedChangesToWorkspace(
              restoreFieldIfNotStale(current, candidateId, fieldKey, snapshot, persistenceKind),
            ),
          )
        }
      }

      if (resolution.authoritativeWorkspace) {
        if (
          wouldRegressWorkspace(
            resolution.authoritativeWorkspace,
            latestWorkspaceRef.current,
            draftVersionsRef.current,
            envelopeRevisionsRef.current,
            queryClient,
          )
        ) {
          syncQueueAndConflictState()
          restoreStaleRemovedField()
          syncWarningAfterResolution()
          return
        }
        const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(
          resolution.authoritativeWorkspace,
          { fromAuthoritativeFetch: true },
        )
        syncQueueAndConflictState()
        commitWorkspace(reapplyUnsavedChangesToWorkspace(resolution.authoritativeWorkspace))
        syncWarningAfterResolution()
        if (recoveredCandidateIds.length > 0) {
          requestAutosaveSchedule(recoveredCandidateIds[0])
        }
        return
      }

      if (resolution.draftResponse) {
        const saved = resolution.draftResponse
        const cachedVersion =
          getCachedWorkspace(queryClient, resolution.sessionId)?.candidates.find(
            (c) => c.candidate_id === candidateId,
          )?.draft.version ?? null
        const trackedVersion = draftVersionsRef.current.get(candidateId) ?? null
        const currentVersion =
          trackedVersion !== null && cachedVersion !== null
            ? Math.max(trackedVersion, cachedVersion)
            : (trackedVersion ?? cachedVersion)
        if (
          currentVersion !== null
          && saved.draft.version !== null
          && saved.draft.version < currentVersion
        ) {
          syncQueueAndConflictState()
          restoreStaleRemovedField()
          syncWarningAfterResolution()
          return
        }
        const existingPending = pendingDraftsRef.current.get(candidateId)
        const existingConflict = conflictedDraftsRef.current.get(candidateId)
        const hasNeedsRefresh = Boolean(
          existingConflict
          && Array.from(existingConflict.fields.values()).some((entry) => entry.needsRefresh),
        )
        const hasStalePending = Boolean(
          existingPending && existingPending.expectedVersion !== saved.draft.version,
        )
        if (hasNeedsRefresh || hasStalePending) {
          const untouchedMerged = mergeSavedDraftIntoWorkspace(latestWorkspaceRef.current, saved)
          reconcileAuthoritativeWorkspace(untouchedMerged, {
            fromAuthoritativeFetch: true,
            candidateIds: new Set([candidateId]),
          })
        } else if (existingConflict) {
          conflictedDraftsRef.current.set(candidateId, {
            ...existingConflict,
            draftId: saved.draft.draft_id,
            expectedVersion: saved.draft.version,
            fields: advanceDraftConflictFieldsVersion(existingConflict.fields, saved.draft.version),
          })
        }
        draftVersionsRef.current.set(candidateId, saved.draft.version)
        const nextPending = pendingDraftsRef.current.get(candidateId)
        if (nextPending && nextPending.expectedVersion === saved.draft.version) {
          upsertPendingDraft(pendingDraftsRef.current, {
            ...nextPending,
            draftId: saved.draft.draft_id,
            expectedVersion: saved.draft.version,
          })
        }
        syncQueueAndConflictState()
        commitWorkspace((current) =>
          reapplyUnsavedChangesToWorkspace(mergeSavedDraftIntoWorkspace(current, saved)),
        )
        syncWarningAfterResolution()
        return
      }

      if (resolution.envelopeResponse) {
        const saved = resolution.envelopeResponse
        const cachedProjection = getCachedWorkspace(queryClient, resolution.sessionId)?.candidates.find(
          (c) => c.candidate_id === candidateId,
        )?.projection_ref
        const cachedRevision =
          cachedProjection?.envelope_id === saved.envelope_id
            ? cachedProjection.envelope_revision
            : undefined
        const trackedRevision = envelopeRevisionsRef.current.get(saved.envelope_id)
        const currentRevision =
          trackedRevision !== undefined && cachedRevision !== undefined
            ? Math.max(trackedRevision, cachedRevision)
            : (trackedRevision ?? cachedRevision)
        if (currentRevision !== undefined && saved.envelope_revision < currentRevision) {
          syncQueueAndConflictState()
          restoreStaleRemovedField()
          syncWarningAfterResolution()
          return
        }
        envelopeRevisionsRef.current.set(saved.envelope_id, saved.envelope_revision)
        advanceEnvelopeRevisionOnConflicts(saved.envelope_id, saved.envelope_revision)
        reconcileSavedEnvelopeNeedsRefresh(saved)
        const nextPending = pendingEnvelopesRef.current.get(candidateId)
        if (nextPending && nextPending.expectedRevision === saved.envelope_revision) {
          upsertPendingEnvelope(
            pendingEnvelopesRef.current,
            updatePendingEnvelopeRevision(nextPending, saved.envelope_revision),
          )
        }
        syncQueueAndConflictState()
        applySavedEnvelopePatch(saved)
        syncWarningAfterResolution()
        return
      }

      syncQueueAndConflictState()
      if (resolution.restoreValues) {
        const hasNewerResolved =
          getResolvedFieldSeq(queryClient, resolution.sessionId, candidateId, fieldKey)
          > resolvedEditSeq
        if (!hasNewerResolved) {
          const baseSnapshot =
            pickFresherSnapshot(priorServerSnapshot, resolution.restoreValues, persistenceKind)
            ?? resolution.restoreValues
          const cachedWorkspace = getCachedWorkspace(queryClient, resolution.sessionId)
          const restoreValues =
            selectFreshFieldRestoreSnapshot(
              baseSnapshot,
              cachedWorkspace,
              candidateId,
              fieldKey,
              persistenceKind,
            ) ?? baseSnapshot
          commitWorkspace((current) =>
            reapplyUnsavedChangesToWorkspace(
              restoreFieldIfNotStale(current, candidateId, fieldKey, restoreValues, persistenceKind),
            ),
          )
        }
      }
      syncWarningAfterResolution()
    }

    // Hydrate any predecessor conflict or pending edit that arrived between initial render and effect.
    if (hub.persisted && hub.persisted.sessionId === session.session_id) {
      let hydratedAny = false
      let hydratedConflict = false
      for (const [cid, draftConflict] of hub.persisted.drafts.entries()) {
        hydratedAny = mergeIncomingDraftConflict(cid, draftConflict) || hydratedAny
      }
      for (const [cid, envelopeConflict] of hub.persisted.envelopes.entries()) {
        hydratedAny = mergeIncomingEnvelopeConflict(cid, envelopeConflict) || hydratedAny
      }
      if (hub.persisted.pendingDrafts) {
        for (const [cid, pendingDraft] of hub.persisted.pendingDrafts.entries()) {
          const result = mergeIncomingPendingDraft(cid, pendingDraft)
          hydratedAny = result.mutated || hydratedAny
          hydratedConflict = result.isolatedConflict || hydratedConflict
        }
      }
      if (hub.persisted.pendingEnvelopes) {
        for (const [cid, pendingEnvelope] of hub.persisted.pendingEnvelopes.entries()) {
          const result = mergeIncomingPendingEnvelope(cid, pendingEnvelope)
          hydratedAny = result.mutated || hydratedAny
          hydratedConflict = result.isolatedConflict || hydratedConflict
        }
      }
      if (hydratedAny) {
        if (hub.persisted.pendingWarning) {
          nonConflictWarningRef.current = hub.persisted.pendingWarning
        } else if (hub.persisted.warning && !CONFLICT_ONLY_WARNINGS.has(hub.persisted.warning)) {
          nonConflictWarningRef.current = hub.persisted.warning
        }
        syncQueueAndConflictState()
        commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
        if (hydratedConflict) {
          setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
        } else if (!warningRef.current) {
          setWarningTracked(
            hub.persisted.warning
            ?? (hasAnyConflicts() ? CONFLICT_DECISION_REQUIRED_WARNING : null),
          )
        }
      }
    }

    const applyPredecessorEnvelopeFieldRejected = (
      sessionId: string,
      candidateId: string,
      fieldKey: string,
      maxEditSeq: number | undefined,
      warningMessage: string,
      restoreSnapshot?: FieldRestoreSnapshot,
      authoritativeCandidate?: CurationCandidate,
    ) => {
      if (!mountedRef.current || activeSessionIdRef.current !== sessionId) {
        return
      }
      const resolvedSeq = getResolvedFieldSeq(queryClient, sessionId, candidateId, fieldKey)
      const activeSeq = getActiveEnvelopeFieldSeq(candidateId, fieldKey)
      const conflictSeq =
        conflictedEnvelopesRef.current.get(candidateId)?.fields.get(fieldKey)?.editSeq ?? 0
      // Ignore obsolete rejections when a newer edit already succeeded, is active, or is conflicted.
      if (
        maxEditSeq !== undefined
        && (maxEditSeq <= resolvedSeq || maxEditSeq < Math.max(activeSeq, conflictSeq))
      ) {
        return
      }
      markFieldRejected(candidateId, fieldKey)
      nonConflictWarningRef.current = warningMessage
      const pending = pendingEnvelopesRef.current.get(candidateId)
      if (pending) {
        let removed = false
        const remainingPatches = new Map<string, PendingEnvelopeFieldPatch>()
        for (const [path, patch] of pending.fieldPatches.entries()) {
          if (
            patch.fieldKey === fieldKey
            && (maxEditSeq === undefined || patch.editSeq === undefined || patch.editSeq <= maxEditSeq)
          ) {
            removed = true
            continue
          }
          remainingPatches.set(path, patch)
        }
        if (removed) {
          upsertPendingEnvelope(pendingEnvelopesRef.current, {
            ...pending,
            fieldPatches: remainingPatches,
          })
        }
      }
      const incomingProj = authoritativeCandidate?.projection_ref
      const currentCand = (
        getCachedWorkspace(queryClient, sessionId) ?? latestWorkspaceRef.current
      ).candidates.find((c) => c.candidate_id === candidateId)
      const currentEnvRev =
        incomingProj
          ? Math.max(
              envelopeRevisionsRef.current.get(incomingProj.envelope_id) ?? 0,
              currentCand?.projection_ref?.envelope_id === incomingProj.envelope_id
                ? currentCand.projection_ref.envelope_revision
                : 0,
            )
          : 0
      if (authoritativeCandidate && incomingProj && incomingProj.envelope_revision >= currentEnvRev) {
        envelopeRevisionsRef.current.set(incomingProj.envelope_id, incomingProj.envelope_revision)
        if (authoritativeCandidate.draft.version !== null) {
          const prevDraftVer = draftVersionsRef.current.get(candidateId) ?? null
          draftVersionsRef.current.set(
            candidateId,
            prevDraftVer !== null
              ? Math.max(prevDraftVer, authoritativeCandidate.draft.version)
              : authoritativeCandidate.draft.version,
          )
        }
        const freshField = findCandidateField(authoritativeCandidate, fieldKey)
        if (freshField) {
          recordAuthoritativeFieldBaseline(
            queryClient,
            sessionId,
            candidateId,
            fieldKey,
            {
              kind: 'envelope',
              envelopeId: incomingProj.envelope_id,
              revision: incomingProj.envelope_revision,
            },
            freshField.value ?? null,
            maxEditSeq ?? 0,
          )
        }
        const { recoveredCandidateIds } = reconcileAuthoritativeWorkspace(
          { ...latestWorkspaceRef.current, candidates: [authoritativeCandidate] },
          { fromAuthoritativeFetch: true, candidateIds: new Set([candidateId]) },
        )
        syncQueueAndConflictState()
        commitWorkspace((current) =>
          reapplyUnsavedChangesToWorkspace(
            mergeAuthoritativeCandidatesIntoWorkspace(
              current,
              { ...current, candidates: [authoritativeCandidate] },
              new Set([candidateId]),
            ),
          ),
        )
        for (const recoveredId of recoveredCandidateIds) {
          requestAutosaveSchedule(recoveredId)
        }
      } else {
        syncQueueAndConflictState()
        if (restoreSnapshot) {
          const resolvedSnapshot =
            selectFreshFieldRestoreSnapshot(
              restoreSnapshot,
              getCachedWorkspace(queryClient, sessionId),
              candidateId,
              fieldKey,
              'envelope',
            ) ?? restoreSnapshot
          commitWorkspace((current) =>
            reapplyUnsavedChangesToWorkspace(
              restoreFieldIfNotStale(current, candidateId, fieldKey, resolvedSnapshot, 'envelope'),
            ),
          )
        }
      }
      setWarningTracked(warningMessage)
    }

    // Establish live listener ownership BEFORE draining buffered handoff state so
    // syncQueueAndConflictState() -> writePersistedConflicts(..., null) during replay
    // never mistakes this newly mounted owner's hub for an inactive settled hub.
    hub.activeListener = {
      mountId: currentMountId,
      onPredecessorDraftConflict: (candidateId, incoming) => {
        if (!mountedRef.current || activeSessionIdRef.current !== incoming.sessionId) {
          return
        }
        if (mergeIncomingDraftConflict(candidateId, incoming)) {
          syncQueueAndConflictState()
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
          setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
        }
      },
      onPredecessorEnvelopeConflict: (candidateId, incoming) => {
        if (!mountedRef.current || activeSessionIdRef.current !== incoming.sessionId) {
          return
        }
        if (mergeIncomingEnvelopeConflict(candidateId, incoming)) {
          syncQueueAndConflictState()
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
          setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
        }
      },
      onPredecessorPendingDraft: (candidateId, incoming, warningMessage) => {
        if (!mountedRef.current || activeSessionIdRef.current !== incoming.sessionId) {
          return
        }
        const result = mergeIncomingPendingDraft(candidateId, incoming)
        if (result.mutated) {
          if (warningMessage !== null && !CONFLICT_ONLY_WARNINGS.has(warningMessage)) {
            nonConflictWarningRef.current = warningMessage
          }
          syncQueueAndConflictState()
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
          if (result.isolatedConflict || hasAnyConflicts()) {
            setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
          } else if (warningMessage !== null) {
            setWarningTracked(warningMessage)
          }
        }
        if (warningMessage === null && pendingDraftsRef.current.has(candidateId)) {
          requestAutosaveSchedule(candidateId)
        }
      },
      onPredecessorPendingEnvelope: (candidateId, incoming, warningMessage) => {
        if (!mountedRef.current || activeSessionIdRef.current !== incoming.sessionId) {
          return
        }
        const result = mergeIncomingPendingEnvelope(candidateId, incoming)
        if (result.mutated) {
          if (warningMessage !== null && !CONFLICT_ONLY_WARNINGS.has(warningMessage)) {
            nonConflictWarningRef.current = warningMessage
          }
          syncQueueAndConflictState()
          commitWorkspace((current) => reapplyUnsavedChangesToWorkspace(current))
          if (result.isolatedConflict || hasAnyConflicts()) {
            setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
          } else if (warningMessage !== null) {
            setWarningTracked(warningMessage)
          }
        }
        if (warningMessage === null && pendingEnvelopesRef.current.has(candidateId)) {
          requestAutosaveSchedule(candidateId)
        }
      },
      onPredecessorEnvelopeFieldRejected: applyPredecessorEnvelopeFieldRejected,
      onPredecessorAuthoritativeWorkspace: (authoritativeWorkspace, deliveryOptions) => {
        if (
          !mountedRef.current
          || authoritativeWorkspace.session.session_id !== activeSessionIdRef.current
        ) {
          return
        }
        // Never regress displayed versions/revisions. Ignore obsolete predecessor
        // GETs when the active mount has no conflicts or pending edits; allow
        // completed predecessor saves (advancing versions) or rejected-edit refreshes
        // to update a clean mount with no in-flight save.
        if (
          wouldRegressScopedCandidates(
            authoritativeWorkspace,
            latestWorkspaceRef.current,
            deliveryOptions?.authoritativeCandidateIds,
            draftVersionsRef.current,
            envelopeRevisionsRef.current,
            queryClient,
          )
        ) {
          // Even if another candidate advanced beyond this predecessor snapshot,
          // still apply any confirmed own-save field transitions so a falsely
          // isolated sequential edit can recover cleanly without regressing workspace state.
          const preRecovered = advancePendingBaselinesForCommittedFields(
            deliveryOptions?.committedFields,
          )
          if (preRecovered.conflictsRecovered) {
            syncQueueAndConflictState()
            if (!hasAnyConflicts() && !hasAnyRejectedFields()) {
              setWarningTracked(null)
            }
            if (preRecovered.recoveredCandidateIds.length > 0) {
              requestAutosaveSchedule(preRecovered.recoveredCandidateIds[0])
            }
          }
          return
        }
        const hasLocalWork = hasAnyConflicts() || hasAnyPending()
        const hasInFlightWork =
          inFlightDraftsRef.current.size > 0 || inFlightEnvelopesRef.current.size > 0
        if (!hasLocalWork && hasInFlightWork) {
          // Retain rejected-edit refreshes (and advancing completed saves) until our
          // in-flight request settles so a rejected duplicate that later fails offline
          // still restores the authoritative server value instead of leaving the
          // rejected value displayed as saved.
          if (
            deliveryOptions?.fromRejectedRefresh
            || (
              deliveryOptions?.fromCompletedSave
              && advancesWorkspaceVersion(
                authoritativeWorkspace,
                latestWorkspaceRef.current,
                draftVersionsRef.current,
                envelopeRevisionsRef.current,
              )
            )
          ) {
            bufferAuthoritativeWorkspaceInHub(
              hub,
              authoritativeWorkspace,
              deliveryOptions?.committedFields,
              deliveryOptions?.authoritativeCandidateIds,
            )
          }
          return
        }
        if (
          !hasLocalWork
          && !deliveryOptions?.fromRejectedRefresh
          && (
            !deliveryOptions?.fromCompletedSave
            || !advancesWorkspaceVersion(
              authoritativeWorkspace,
              latestWorkspaceRef.current,
              draftVersionsRef.current,
              envelopeRevisionsRef.current,
            )
          )
        ) {
          return
        }
        const preRecovered = advancePendingBaselinesForCommittedFields(deliveryOptions?.committedFields)
        const scopedCandidateIds = deliveryOptions?.authoritativeCandidateIds
        const { conflictsMutated, promotedToDecision, recoveredCandidateIds } =
          reconcileAuthoritativeWorkspace(authoritativeWorkspace, {
            fromAuthoritativeFetch: true,
            ...(scopedCandidateIds ? { candidateIds: scopedCandidateIds } : {}),
          })
        syncQueueAndConflictState()
        commitWorkspace((current) =>
          reapplyUnsavedChangesToWorkspace(
            mergeAuthoritativeCandidatesIntoWorkspace(
              current,
              authoritativeWorkspace,
              scopedCandidateIds,
            ),
          ),
        )
        if (promotedToDecision) {
          setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
        } else if (
          (conflictsMutated || preRecovered.conflictsRecovered)
          && !hasAnyConflicts()
          && !hasAnyRejectedFields()
        ) {
          setWarningTracked(null)
        }
        const allRecovered = Array.from(
          new Set([...preRecovered.recoveredCandidateIds, ...recoveredCandidateIds]),
        )
        if (allRecovered.length > 0) {
          requestAutosaveSchedule(allRecovered[0])
        }
      },
      onPredecessorRefreshFailed: (warningMessage) => {
        if (mountedRef.current && hasAnyConflicts()) {
          setWarningTracked(warningMessage)
        }
      },
      onPredecessorFieldResolved: applyPredecessorFieldResolution,
      onHubInFlightChanged: () => {
        if (mountedRef.current) {
          setHasHubInFlight(hasPredecessorHubInFlight(queryClient, session.session_id, currentMountId))
        }
      },
    }

    // Replay any envelope rejections that settled while no editor was mounted so
    // rejected values never appear saved and warning/wasFieldRejected stay intact.
    if (hub.pendingEnvelopeRejections.length > 0) {
      const rejections = hub.pendingEnvelopeRejections.splice(0, hub.pendingEnvelopeRejections.length)
      for (const rejection of rejections) {
        applyPredecessorEnvelopeFieldRejected(
          rejection.sessionId,
          rejection.candidateId,
          rejection.fieldKey,
          rejection.maxEditSeq,
          rejection.warningMessage,
          rejection.restoreSnapshot,
          rejection.authoritativeCandidate,
        )
      }
    }

    // Replay any Keep/Discard resolutions or authoritative refreshes that completed
    // while no editor was mounted so cached workspaces never display discarded/stale values.
    if (hub.pendingResolutions.length > 0) {
      const resolutions = hub.pendingResolutions.splice(0, hub.pendingResolutions.length)
      for (const resolution of resolutions) {
        applyPredecessorFieldResolution(resolution)
      }
    }
    if (hub.pendingAuthoritativeWorkspace) {
      const bufferedWorkspace = hub.pendingAuthoritativeWorkspace
      const bufferedCandidateIds = hub.pendingAuthoritativeCandidateIds
      const bufferedCommittedFields = hub.pendingCommittedFields.splice(
        0,
        hub.pendingCommittedFields.length,
      )
      hub.pendingAuthoritativeWorkspace = null
      hub.pendingAuthoritativeCandidateIds = null
      if (
        bufferedWorkspace.session.session_id === session.session_id
        && !wouldRegressScopedCandidates(
          bufferedWorkspace,
          latestWorkspaceRef.current,
          bufferedCandidateIds,
          draftVersionsRef.current,
          envelopeRevisionsRef.current,
          queryClient,
        )
      ) {
        const preRecovered = advancePendingBaselinesForCommittedFields(bufferedCommittedFields)
        const { conflictsMutated, promotedToDecision, recoveredCandidateIds } =
          reconcileAuthoritativeWorkspace(bufferedWorkspace, {
            fromAuthoritativeFetch: true,
            ...(bufferedCandidateIds ? { candidateIds: bufferedCandidateIds } : {}),
          })
        syncQueueAndConflictState()
        commitWorkspace((current) =>
          reapplyUnsavedChangesToWorkspace(
            mergeAuthoritativeCandidatesIntoWorkspace(
              current,
              bufferedWorkspace,
              bufferedCandidateIds,
            ),
          ),
        )
        if (promotedToDecision) {
          setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
        } else if (hasAnyConflicts()) {
          if (!warningRef.current) {
            setWarningTracked(CONFLICT_DECISION_REQUIRED_WARNING)
          }
        } else if (
          (conflictsMutated || preRecovered.conflictsRecovered || !hasAnyPending())
          && !hasAnyRejectedFields()
        ) {
          setWarningTracked(null)
        }
        const allRecovered = Array.from(
          new Set([...preRecovered.recoveredCandidateIds, ...recoveredCandidateIds]),
        )
        if (allRecovered.length > 0) {
          requestAutosaveSchedule(allRecovered[0])
        }
      }
    }

    setHasHubInFlight(hasPredecessorHubInFlight(queryClient, session.session_id, currentMountId))

    return () => {
      if (hub.activeListener?.mountId === currentMountId) {
        hub.activeListener = null
      }
    }
  }, [
    advanceEnvelopeRevisionOnConflicts,
    advancePendingBaselinesForCommittedFields,
    applySavedEnvelopePatch,
    clearFieldRejected,
    commitWorkspace,
    hasAnyConflicts,
    hasAnyPending,
    hasAnyRejectedFields,
    markFieldRejected,
    queryClient,
    reapplyUnsavedChangesToWorkspace,
    reconcileAuthoritativeWorkspace,
    reconcileSavedEnvelopeNeedsRefresh,
    requestAutosaveSchedule,
    session.session_id,
    setWarningTracked,
    syncQueueAndConflictState,
    syncWarningAfterResolution,
  ])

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
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      if (hasAnyConflicts()) {
        event.preventDefault()
        event.returnValue = ''
      }
      persistConflictsForWorkspace(latestWorkspaceRef.current)
      void flushAllPendingChangesRef.current?.({ keepalive: true, updateState: false })
      void pauseSessionRef.current?.({ keepalive: true, updateState: false })
    }

    window.addEventListener('beforeunload', handleBeforeUnload)
    return () => window.removeEventListener('beforeunload', handleBeforeUnload)
  }, [hasAnyConflicts, persistConflictsForWorkspace])

  useEffect(() => {
    mountedRef.current = true
    const currentMountId = mountIdRef.current

    return () => {
      mountedRef.current = false
      const closingSessionId = activeSessionIdRef.current
      if (isResetMount(queryClient, currentMountId)) {
        return
      }
      persistConflictsForWorkspace(latestWorkspaceRef.current)
      void flushAllPendingChangesRef.current?.({ keepalive: true, updateState: false })
      void pauseSessionRef.current?.({ keepalive: true, updateState: false })
      evictSessionHubIfSettled(queryClient, closingSessionId)
    }
  }, [persistConflictsForWorkspace, queryClient])

  const hasConflicts = fieldConflicts.length > 0

  return {
    debounceMs,
    dirtyFieldKeys,
    isDirty: dirtyFieldKeys.length > 0,
    hasPendingEdits: hasQueuedEdits || hasConflicts || isSaving || hasHubInFlight,
    hasConflicts,
    fieldConflicts,
    isSaving,
    warning,
    queueFieldChange,
    queueFieldChanges,
    flush,
    refreshFieldConflict,
    confirmFieldConflict,
    discardFieldConflict,
    getFieldConflict,
    hasConflictsNow,
    isFieldPendingOrConflicted,
    wasFieldRejected,
    submitEnvelopeEdit,
    clearWarning,
  }
}
