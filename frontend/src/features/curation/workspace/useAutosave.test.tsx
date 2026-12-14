import { type ReactNode, useCallback, useContext, useMemo, useState } from 'react'
import { QueryClient, QueryClientContext, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  CurationReviewSession,
  CurationWorkspace,
} from '@/features/curation/types'
import {
  CurationWorkspaceProvider,
  useCurationWorkspaceContext,
} from './CurationWorkspaceContext'
import {
  CONFLICT_DECISION_REQUIRED_WARNING,
  DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
  ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING,
  clearAutosaveSessionHubs,
  getRetainedAutosaveSessionIds,
  useAutosave,
} from './useAutosave'
import { notifyQueryClientReset } from '@/lib/queryClientReset'
import { useSessionHydration } from './useSessionHydration'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

const serviceMocks = vi.hoisted(() => ({
  autosaveCurationCandidateDraft: vi.fn(),
  fetchCurationWorkspace: vi.fn(),
  patchCurationEnvelopeField: vi.fn(),
  updateCurationSession: vi.fn(),
}))

vi.mock('@/features/curation/services/curationWorkspaceService', () => ({
  autosaveCurationCandidateDraft: serviceMocks.autosaveCurationCandidateDraft,
  fetchCurationWorkspace: serviceMocks.fetchCurationWorkspace,
  patchCurationEnvelopeField: serviceMocks.patchCurationEnvelopeField,
  updateCurationSession: serviceMocks.updateCurationSession,
}))

function buildWorkspace(
  status: CurationReviewSession['status'] = 'in_progress',
): CurationWorkspace {
  return {
    entity_tags: [],
    review_rows: [],
    session: {
      session_id: 'session-1',
      status,
      adapter: {
        adapter_key: 'gene',
        display_label: 'Gene',
        metadata: {},
      },
      document: {
        document_id: 'document-1',
        files: [singleMainPdfFile({ documentId: 'document-1' })],
        title: 'Workspace document',
      },
      progress: {
        total_candidates: 1,
        reviewed_candidates: 0,
        pending_candidates: 1,
        accepted_candidates: 0,
        rejected_candidates: 0,
        manual_candidates: 0,
      },
      current_candidate_id: 'candidate-1',
      prepared_at: '2026-03-20T12:00:00Z',
      warnings: [],
      tags: [],
      session_version: 1,
      extraction_results: [],
    },
    candidates: [
      {
        candidate_id: 'candidate-1',
        session_id: 'session-1',
        source: 'manual',
        status: 'pending',
        order: 0,
        adapter_key: 'gene',
        display_label: 'Candidate 1',
        draft: {
          draft_id: 'draft-1',
          candidate_id: 'candidate-1',
          adapter_key: 'gene',
          version: 1,
          fields: [
            {
              field_key: 'gene_symbol',
              label: 'Gene symbol',
              value: 'BRCA1',
              seed_value: 'BRCA1',
              order: 0,
              required: true,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              metadata: {},
            },
          ],
          created_at: '2026-03-20T12:00:00Z',
          updated_at: '2026-03-20T12:00:00Z',
          metadata: {},
        },
        evidence_anchors: [],
        created_at: '2026-03-20T12:00:00Z',
        updated_at: '2026-03-20T12:00:00Z',
        metadata: {},
      },
    ],
    active_candidate_id: 'candidate-1',
    queue_context: null,
    action_log: [],
    submission_history: [],
    saved_view_context: null,
  }
}

function buildSavedWorkspaceResponse({
  status = 'in_progress',
  value = 'BRCA2',
  version = 2,
}: {
  status?: CurationReviewSession['status']
  value?: string
  version?: number
} = {}) {
  const lastSavedMinute = String(version).padStart(2, '0')
  const workspace = buildWorkspace('in_progress')
  const savedCandidate = {
    ...workspace.candidates[0],
    draft: {
      ...workspace.candidates[0].draft,
      version,
      last_saved_at: `2026-03-20T12:${lastSavedMinute}:00Z`,
      fields: [
        {
          ...workspace.candidates[0].draft.fields[0],
          value,
          dirty: false,
        },
      ],
    },
  }

  return {
    candidate: savedCandidate,
    draft: savedCandidate.draft,
    validation_snapshot: null,
    action_log_entry: null,
    session: {
      ...workspace.session,
      status,
    },
  }
}

function buildEnvelopeWorkspace({
  includeSecondaryField = false,
}: {
  includeSecondaryField?: boolean
} = {}): CurationWorkspace {
  const workspace = buildWorkspace()
  const baseField = workspace.candidates[0].draft.fields[0]
  const envelopeCandidate = {
    ...workspace.candidates[0],
    projection_ref: {
      envelope_id: 'envelope-1',
      object_id: 'object-1',
      envelope_revision: 7,
    },
    draft: {
      ...workspace.candidates[0].draft,
      fields: [
        {
          ...baseField,
          metadata: {
            source_field_path: 'gene.symbol',
          },
        },
        ...(includeSecondaryField
          ? [
              {
                ...baseField,
                field_key: 'gene_name',
                label: 'Gene name',
                value: 'breast cancer 1',
                seed_value: 'breast cancer 1',
                order: 1,
                metadata: {
                  source_field_path: 'gene.name',
                },
              },
            ]
          : []),
      ],
    },
  }

  return {
    ...workspace,
    candidates: [envelopeCandidate],
  }
}

function buildEnvelopePatchResponse({
  workspace,
  value,
  before,
  previousRevision,
  envelopeRevision,
  fieldKey = 'gene_symbol',
  fieldPath = 'gene.symbol',
}: {
  workspace: CurationWorkspace
  value: unknown
  before: unknown
  previousRevision: number
  envelopeRevision: number
  fieldKey?: string
  fieldPath?: string
}) {
  const candidate = workspace.candidates[0]
  const projectionRef = candidate.projection_ref ?? {
    envelope_id: 'envelope-1',
    object_id: 'object-1',
    envelope_revision: previousRevision,
  }
  const patchedCandidate = {
    ...candidate,
    projection_ref: {
      ...projectionRef,
      envelope_revision: envelopeRevision,
    },
    draft: {
      ...candidate.draft,
      version: envelopeRevision,
      fields: candidate.draft.fields.map((field) => {
        const sourceFieldPath = field.metadata.source_field_path
        const resolvedFieldPath =
          typeof sourceFieldPath === 'string' && sourceFieldPath.trim().length > 0
            ? sourceFieldPath.trim()
            : field.field_key

        return field.field_key === fieldKey || resolvedFieldPath === fieldPath
          ? {
              ...field,
              value,
              seed_value: value,
              dirty: false,
              stale_validation: true,
            }
          : field
      }),
    },
  }

  return {
    accepted: true,
    envelope_id: projectionRef.envelope_id,
    previous_revision: previousRevision,
    envelope_revision: envelopeRevision,
    object_id: projectionRef.object_id,
    object_type: 'gene',
    field_path: fieldPath,
    operation: 'replace',
    before,
    value,
    projection_ref: patchedCandidate.projection_ref,
    candidates: [patchedCandidate],
    session: workspace.session,
    action_log_entry: null,
    history_event_ids: [`history-${envelopeRevision}`],
  }
}

function createDeferred<T>() {
  let resolvePromise!: (value: T) => void
  let rejectPromise!: (reason?: unknown) => void

  const promise = new Promise<T>((resolve, reject) => {
    resolvePromise = resolve
    rejectPromise = reject
  })

  return {
    promise,
    resolve: resolvePromise,
    reject: rejectPromise,
  }
}

const AUTOSAVE_SETTLE_MS = 50

function createWrapper(initialWorkspace: CurationWorkspace, sharedQueryClient?: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    const existingQueryClient = useContext(QueryClientContext)
    const [fallbackQueryClient] = useState(
      () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    )
    const [workspace, setWorkspaceState] = useState(initialWorkspace)
    const [activeCandidateId, setActiveCandidateId] = useState<string | null>(
      initialWorkspace.active_candidate_id ?? initialWorkspace.session.current_candidate_id ?? null,
    )
    const setWorkspace = useCallback(
      (
        nextWorkspace:
          | CurationWorkspace
          | ((currentWorkspace: CurationWorkspace) => CurationWorkspace),
      ) => {
        setWorkspaceState((currentWorkspace) =>
          typeof nextWorkspace === 'function'
            ? nextWorkspace(currentWorkspace)
            : nextWorkspace,
        )
      },
      [],
    )
    const setActiveCandidate = useCallback((candidateId: string | null) => {
      setActiveCandidateId(candidateId)
    }, [])

    const activeCandidate = useMemo(
      () =>
        workspace.candidates.find((candidate) => candidate.candidate_id === activeCandidateId) ??
        null,
      [activeCandidateId, workspace.candidates],
    )
    const contextValue = useMemo(
      () => ({
        workspace,
        setWorkspace,
        session: workspace.session,
        candidates: workspace.candidates,
        activeCandidateId,
        activeCandidate,
        setActiveCandidate,
      }),
      [
        activeCandidate,
        activeCandidateId,
        setActiveCandidate,
        setWorkspace,
        workspace,
      ],
    )

    const content = (
      <CurationWorkspaceProvider value={contextValue}>
        {children}
      </CurationWorkspaceProvider>
    )
    if (sharedQueryClient) {
      return <QueryClientProvider client={sharedQueryClient}>{content}</QueryClientProvider>
    }
    if (existingQueryClient) {
      return content
    }
    return <QueryClientProvider client={fallbackQueryClient}>{content}</QueryClientProvider>
  }
}

describe('useAutosave', () => {
  beforeEach(() => {
    serviceMocks.autosaveCurationCandidateDraft.mockReset()
    serviceMocks.fetchCurationWorkspace.mockReset()
    serviceMocks.patchCurationEnvelopeField.mockReset()
    serviceMocks.updateCurationSession.mockReset()
  })

  afterEach(() => {
    vi.clearAllMocks()
    vi.restoreAllMocks()
    vi.unstubAllEnvs()
  })

  it('debounces autosave writes and marks a new session in progress on first edit', async () => {
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...buildWorkspace('in_progress').session,
        current_candidate_id: 'candidate-1',
      },
      action_log_entry: null,
    })
    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValue(
      buildSavedWorkspaceResponse(),
    )
    const initialWorkspace = buildWorkspace('new')
    delete initialWorkspace.active_candidate_id

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(initialWorkspace),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    expect(result.current.autosave.dirtyFieldKeys).toEqual(['gene_symbol'])
    expect(result.current.autosave.hasPendingEdits).toBe(true)
    expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA2')
    expect(serviceMocks.updateCurationSession).toHaveBeenCalledWith({
      session_id: 'session-1',
      status: 'in_progress',
    })

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    const [request] = serviceMocks.autosaveCurationCandidateDraft.mock.calls[0]
    expect(request).toMatchObject({
      session_id: 'session-1',
      candidate_id: 'candidate-1',
      draft_id: 'draft-1',
      expected_version: 1,
      autosave: true,
      field_changes: [
        {
          field_key: 'gene_symbol',
          value: 'BRCA2',
        },
      ],
    })

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })
    expect(result.current.context.activeCandidate?.draft.version).toBe(2)
    expect(result.current.context.workspace.active_candidate_id).toBe('candidate-1')
    expect(result.current.context.workspace.session.current_candidate_id).toBe('candidate-1')
    expect(result.current.autosave.isDirty).toBe(false)
    expect(result.current.autosave.hasPendingEdits).toBe(false)
    expect(result.current.autosave.warning).toBeNull()
  })

  it('uses the confirmed revision and timestamp for each sibling changed by one envelope save', async () => {
    const workspace = buildEnvelopeWorkspace()
    const candidate = workspace.candidates[0]
    const sibling = {
      ...candidate, candidate_id: 'candidate-2',
      projection_ref: { envelope_id: 'envelope-1', object_id: 'object-2', envelope_revision: 7 },
    }
    workspace.candidates.push(sibling)
    const response = buildEnvelopePatchResponse({
      workspace, value: 'BRCA2', before: 'BRCA1', previousRevision: 7, envelopeRevision: 8,
    })
    const updatedAt = '2026-03-20T12:10:00Z'
    const updated = [
      { ...response.candidates[0], updated_at: updatedAt },
      { ...sibling, updated_at: updatedAt, projection_ref: { ...sibling.projection_ref, envelope_revision: 8 } },
    ]
    serviceMocks.patchCurationEnvelopeField.mockResolvedValue({ ...response, candidates: updated })
    const { result } = renderHook(() => ({
      autosave: useAutosave({ debounceMs: 60_000 }), context: useCurationWorkspaceContext(),
    }), { wrapper: createWrapper(workspace) })

    act(() => result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' }))
    await act(async () => { expect(await result.current.autosave.flush()).toBe(true) })
    expect(result.current.context.workspace.candidates).toEqual(updated)
    expect(serviceMocks.fetchCurationWorkspace).not.toHaveBeenCalled()
  })

  it('sends explicit confirmation even when the envelope field value is unchanged', async () => {
    const workspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockResolvedValue(buildEnvelopePatchResponse({
      workspace, value: 'BRCA1', before: 'BRCA1', previousRevision: 7, envelopeRevision: 8,
    }))
    const { result } = renderHook(() => useAutosave({ debounceMs: 10 }), { wrapper: createWrapper(workspace) })
    act(() => result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA1', confirm_unresolved: true }))
    await act(async () => { await result.current.flush() })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledWith(expect.objectContaining({
      before: 'BRCA1', value: 'BRCA1', confirm_unresolved: true, expected_revision: 7,
    }), expect.anything())
  })

  it('sends confirm_unresolved when reverting a dirty envelope-backed collection to its extracted value', async () => {
    const baseWorkspace = buildEnvelopeWorkspace()
    const baseCandidate = baseWorkspace.candidates[0]
    const baseField = baseCandidate.draft.fields[0]
    const workspace: CurationWorkspace = {
      ...baseWorkspace,
      candidates: [
        {
          ...baseCandidate,
          draft: {
            ...baseCandidate.draft,
            fields: [
              {
                ...baseField,
                field_key: 'authors',
                label: 'Authors',
                value: ['Ada Lovelace', 'Grace Hopper'],
                seed_value: ['Ada Lovelace'],
                dirty: true,
                metadata: {
                  source_field_path: 'citation.authors',
                },
              },
            ],
          },
        },
      ],
    }
    serviceMocks.patchCurationEnvelopeField.mockResolvedValue(buildEnvelopePatchResponse({
      workspace,
      fieldKey: 'authors',
      fieldPath: 'citation.authors',
      before: ['Ada Lovelace', 'Grace Hopper'],
      value: ['Ada Lovelace'],
      previousRevision: 7,
      envelopeRevision: 8,
    }))

    const { result } = renderHook(() => useAutosave({ debounceMs: 10 }), {
      wrapper: createWrapper(workspace),
    })

    act(() => {
      result.current.queueFieldChange({
        field_key: 'authors',
        revert_to_seed: true,
        confirm_unresolved: true,
      })
    })

    let flushed = false
    await act(async () => {
      flushed = await result.current.flush()
    })

    expect(flushed).toBe(true)
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledWith({
      session_id: 'session-1',
      envelope_id: 'envelope-1',
      expected_revision: 7,
      object_id: 'object-1',
      field_path: 'citation.authors',
      operation: 'replace',
      before: ['Ada Lovelace', 'Grace Hopper'],
      value: ['Ada Lovelace'],
      confirm_unresolved: true,
    }, {
      keepalive: undefined,
    })
  })

  it('patches envelope-backed fields by object id, field path, revision, and before value', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()

    serviceMocks.patchCurationEnvelopeField.mockResolvedValue(
      buildEnvelopePatchResponse({
        workspace: envelopeWorkspace,
        value: 'BRCA2',
        before: 'BRCA1',
        previousRevision: 7,
        envelopeRevision: 8,
      }),
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(envelopeWorkspace),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA2')

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })

    expect(serviceMocks.autosaveCurationCandidateDraft).not.toHaveBeenCalled()
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledWith({
      session_id: 'session-1',
      envelope_id: 'envelope-1',
      expected_revision: 7,
      object_id: 'object-1',
      field_path: 'gene.symbol',
      operation: 'replace',
      before: 'BRCA1',
      value: 'BRCA2',
    }, {
      keepalive: undefined,
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(8)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA2',
        dirty: false,
        stale_validation: true,
      })
    })
  })

  it('keeps unsent envelope batch fields visible and dirty after an earlier field saves', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace({ includeSecondaryField: true })
    const firstEnvelopePatch = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
    const secondEnvelopePatch = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()

    serviceMocks.patchCurationEnvelopeField
      .mockImplementationOnce(() => firstEnvelopePatch.promise)
      .mockImplementationOnce(() => secondEnvelopePatch.promise)

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(envelopeWorkspace),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChanges([
        {
          field_key: 'gene_symbol',
          value: 'BRCA2',
        },
        {
          field_key: 'gene_name',
          value: 'BRCA1 related',
        },
      ])
    })

    expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA2')
    expect(result.current.context.activeCandidate?.draft.fields[1].value).toBe('BRCA1 related')

    await waitFor(() => {
      expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
    })
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[0]?.[0]).toMatchObject({
      expected_revision: 7,
      object_id: 'object-1',
      field_path: 'gene.symbol',
      before: 'BRCA1',
      value: 'BRCA2',
    })

    const firstPatchResponse = buildEnvelopePatchResponse({
      workspace: envelopeWorkspace,
      value: 'BRCA2',
      before: 'BRCA1',
      previousRevision: 7,
      envelopeRevision: 8,
    })

    await act(async () => {
      firstEnvelopePatch.resolve(firstPatchResponse)
      await firstEnvelopePatch.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(8)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA2',
        dirty: false,
      })
      expect(result.current.context.activeCandidate?.draft.fields[1]).toMatchObject({
        value: 'BRCA1 related',
        dirty: true,
      })
      expect(result.current.autosave.isDirty).toBe(true)
    })

    await waitFor(() => {
      expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    })
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      expected_revision: 8,
      object_id: 'object-1',
      field_path: 'gene.name',
      before: 'breast cancer 1',
      value: 'BRCA1 related',
    })

    await act(async () => {
      secondEnvelopePatch.reject(new Error('validation conflict'))
      await secondEnvelopePatch.promise.catch(() => undefined)
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.fields[1]).toMatchObject({
        value: 'BRCA1 related',
        dirty: true,
      })
      expect(result.current.autosave.warning).toBe(
        'Autosave could not patch the envelope field. Your edits remain local and can be retried.',
      )
    })

    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
      buildEnvelopePatchResponse({
        workspace: {
          ...envelopeWorkspace,
          candidates: firstPatchResponse.candidates,
        },
        fieldKey: 'gene_name',
        fieldPath: 'gene.name',
        value: 'BRCA1 related',
        before: 'breast cancer 1',
        previousRevision: 8,
        envelopeRevision: 9,
      }),
    )

    await act(async () => {
      await result.current.autosave.flush()
    })
  })

  it('keeps newer queued envelope edits dirty after an in-flight patch completes', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    const firstEnvelopePatch = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
    const secondEnvelopePatch = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()

    serviceMocks.patchCurationEnvelopeField
      .mockImplementationOnce(() => firstEnvelopePatch.promise)
      .mockImplementationOnce(() => secondEnvelopePatch.promise)

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(envelopeWorkspace),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await waitFor(() => {
      expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
    })
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[0]?.[0]).toMatchObject({
      expected_revision: 7,
      object_id: 'object-1',
      field_path: 'gene.symbol',
      before: 'BRCA1',
      value: 'BRCA2',
    })

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })

    expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA3')
    expect(result.current.autosave.isDirty).toBe(true)

    const firstPatchResponse = buildEnvelopePatchResponse({
      workspace: envelopeWorkspace,
      value: 'BRCA2',
      before: 'BRCA1',
      previousRevision: 7,
      envelopeRevision: 8,
    })

    await act(async () => {
      firstEnvelopePatch.resolve(firstPatchResponse)
      await firstEnvelopePatch.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(8)
      expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA3')
      expect(result.current.autosave.isDirty).toBe(true)
    })

    await waitFor(() => {
      expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    })
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      expected_revision: 8,
      object_id: 'object-1',
      field_path: 'gene.symbol',
      before: 'BRCA2',
      value: 'BRCA3',
    })

    await act(async () => {
      secondEnvelopePatch.resolve(
        buildEnvelopePatchResponse({
          workspace: {
            ...envelopeWorkspace,
            candidates: firstPatchResponse.candidates,
          },
          value: 'BRCA3',
          before: 'BRCA2',
          previousRevision: 8,
          envelopeRevision: 9,
        }),
      )
      await secondEnvelopePatch.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(9)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA3',
        dirty: false,
        stale_validation: true,
      })
      expect(result.current.autosave.isDirty).toBe(false)
    })
  })

  it('keeps newer queued edits dirty and advances expected_version after an in-flight save completes', async () => {
    const firstAutosave = createDeferred<ReturnType<typeof buildSavedWorkspaceResponse>>()
    const secondAutosave = createDeferred<ReturnType<typeof buildSavedWorkspaceResponse>>()

    serviceMocks.autosaveCurationCandidateDraft
      .mockImplementationOnce(() => firstAutosave.promise)
      .mockImplementationOnce(() => secondAutosave.promise)

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[0]?.[0]).toMatchObject({
      expected_version: 1,
      field_changes: [
        {
          field_key: 'gene_symbol',
          value: 'BRCA2',
        },
      ],
    })

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })

    await act(async () => {
      firstAutosave.resolve(buildSavedWorkspaceResponse({ value: 'BRCA2', version: 2 }))
      await firstAutosave.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.version).toBe(2)
      expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA3')
      expect(result.current.autosave.isDirty).toBe(true)
    })

    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0]).toMatchObject({
      expected_version: 2,
      field_changes: [
        {
          field_key: 'gene_symbol',
          value: 'BRCA3',
        },
      ],
    })

    await act(async () => {
      secondAutosave.resolve(buildSavedWorkspaceResponse({ value: 'BRCA3', version: 3 }))
      await secondAutosave.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.version).toBe(3)
      expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA3')
      expect(result.current.autosave.isDirty).toBe(false)
    })
  })

  it('bounds an explicit draft flush and preserves failed work for the next pass', async () => {
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(
      new Error('persistent outage'),
    )

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    let firstFlushSucceeded = true
    await act(async () => {
      firstFlushSucceeded = await result.current.flush()
    })

    expect(firstFlushSucceeded).toBe(false)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(result.current.isDirty).toBe(true)

    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce(
      buildSavedWorkspaceResponse(),
    )
    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(3)
  })

  it('bounds an explicit envelope flush and preserves failed work for the next pass', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(
      new Error('persistent outage'),
    )

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(envelopeWorkspace),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    let firstFlushSucceeded = true
    await act(async () => {
      firstFlushSucceeded = await result.current.flush()
    })

    expect(firstFlushSucceeded).toBe(false)
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
    expect(result.current.isDirty).toBe(true)

    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
      buildEnvelopePatchResponse({
        workspace: envelopeWorkspace,
        value: 'BRCA2',
        before: 'BRCA1',
        previousRevision: 7,
        envelopeRevision: 8,
      }),
    )
    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
  })

  it('attempts mixed draft and envelope maps once per candidate in one flush pass', async () => {
    const draftWorkspace = buildWorkspace()
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(
      new Error('persistent draft outage'),
    )
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(
      new Error('persistent envelope outage'),
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(draftWorkspace),
      },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
      result.current.context.setWorkspace(envelopeWorkspace)
    })
    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })

    let firstFlushSucceeded = true
    await act(async () => {
      firstFlushSucceeded = await result.current.autosave.flush()
    })

    expect(firstFlushSucceeded).toBe(false)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)

    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce(
      buildSavedWorkspaceResponse(),
    )
    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
      buildEnvelopePatchResponse({
        workspace: envelopeWorkspace,
        value: 'BRCA3',
        before: 'BRCA1',
        previousRevision: 7,
        envelopeRevision: 8,
      }),
    )
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(true)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(3)
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
  })

  it('leaves an edit queued during an explicit flush for a later pass', async () => {
    const firstAutosave = createDeferred<ReturnType<typeof buildSavedWorkspaceResponse>>()
    serviceMocks.autosaveCurationCandidateDraft
      .mockImplementationOnce(() => firstAutosave.promise)
      .mockResolvedValueOnce(buildSavedWorkspaceResponse({ value: 'BRCA3', version: 3 }))

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    let firstFlush!: Promise<boolean>
    act(() => {
      firstFlush = result.current.flush()
    })
    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    })

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })

    await act(async () => {
      firstAutosave.resolve(buildSavedWorkspaceResponse({ value: 'BRCA2', version: 2 }))
      expect(await firstFlush).toBe(true)
    })

    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(result.current.isDirty).toBe(true)
    expect(result.current.dirtyFieldKeys).toEqual(['gene_symbol'])

    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
  })

  it('flushes pending autosave work during unmount', async () => {
    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValue(
      buildSavedWorkspaceResponse(),
    )

    const { result, unmount } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await act(async () => {
      unmount()
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
  })

  it('bounds a persistently failing unmount flush', async () => {
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(
      new Error('persistent outage'),
    )

    const { result, unmount } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    act(() => {
      unmount()
    })
    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    })
    await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
  })

  it('pauses a new session on unmount after the in-progress transition settles', async () => {
    const inProgressRequest = createDeferred<{
      session: CurationReviewSession
      action_log_entry: null
    }>()

    serviceMocks.updateCurationSession
      .mockImplementationOnce(() => inProgressRequest.promise)
      .mockResolvedValueOnce({
        session: {
          ...buildWorkspace('paused').session,
          current_candidate_id: 'candidate-1',
        },
        action_log_entry: null,
      })
    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValue(
      buildSavedWorkspaceResponse(),
    )

    const { result, unmount } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      {
        wrapper: createWrapper(buildWorkspace('new')),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    expect(serviceMocks.updateCurationSession).toHaveBeenCalledWith({
      session_id: 'session-1',
      status: 'in_progress',
    })

    act(() => {
      unmount()
    })
    expect(serviceMocks.updateCurationSession).toHaveBeenCalledTimes(1)

    await act(async () => {
      inProgressRequest.resolve({
        session: {
          ...buildWorkspace('in_progress').session,
          current_candidate_id: 'candidate-1',
        },
        action_log_entry: null,
      })
      await inProgressRequest.promise
    })

    await waitFor(() => {
      expect(serviceMocks.updateCurationSession).toHaveBeenCalledTimes(2)
    })
    expect(serviceMocks.updateCurationSession.mock.calls[1]).toEqual([
      {
        session_id: 'session-1',
        status: 'paused',
      },
      {
        keepalive: true,
      },
    ])
  })

  it('does not let a stale lifecycle response reclaim a newer candidate selection', async () => {
    const inProgressRequest = createDeferred<{
      session: CurationReviewSession
      action_log_entry: null
    }>()
    const candidateRequest = createDeferred<{
      session: CurationReviewSession
      action_log_entry: null
    }>()
    const initialWorkspace = buildWorkspace('new')
    initialWorkspace.candidates.push({
      ...initialWorkspace.candidates[0],
      candidate_id: 'candidate-2',
      display_label: 'Candidate 2',
      order: 1,
      draft: {
        ...initialWorkspace.candidates[0].draft,
        draft_id: 'draft-2',
        candidate_id: 'candidate-2',
      },
    })

    serviceMocks.updateCurationSession.mockImplementation((request) => {
      if (request.status === 'in_progress') {
        return inProgressRequest.promise
      }
      if (request.current_candidate_id === 'candidate-2') {
        return candidateRequest.promise
      }
      throw new Error('Unexpected session mutation')
    })

    const { result, rerender } = renderHook(
      ({ routeCandidateId }: { routeCandidateId: string }) => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        hydration: useSessionHydration({ routeCandidateId }),
        context: useCurationWorkspaceContext(),
      }),
      {
        wrapper: createWrapper(initialWorkspace),
        initialProps: { routeCandidateId: 'candidate-1' },
      },
    )

    await waitFor(() => expect(result.current.hydration.isHydrated).toBe(true))

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => expect(serviceMocks.updateCurationSession).toHaveBeenCalledTimes(1))

    rerender({ routeCandidateId: 'candidate-2' })
    await waitFor(() => expect(serviceMocks.updateCurationSession).toHaveBeenCalledTimes(2))

    candidateRequest.resolve({
      session: {
        ...buildWorkspace('new').session,
        current_candidate_id: 'candidate-2',
        session_version: 2,
      },
      action_log_entry: null,
    })
    await act(async () => candidateRequest.promise)

    inProgressRequest.resolve({
      session: {
        ...buildWorkspace('in_progress').session,
        current_candidate_id: 'candidate-1',
      },
      action_log_entry: null,
    })
    await act(async () => inProgressRequest.promise)

    expect(result.current.context.activeCandidateId).toBe('candidate-2')
    expect(result.current.context.workspace.active_candidate_id).toBe('candidate-2')
    expect(result.current.context.workspace.session.current_candidate_id).toBe('candidate-2')
    expect(result.current.context.workspace.session.status).toBe('in_progress')
    expect(result.current.context.workspace.session.session_version).toBe(2)

    const requests = serviceMocks.updateCurationSession.mock.calls.map(([request]) => request)
    expect(requests[0]).toEqual({
      session_id: 'session-1',
      status: 'in_progress',
    })
    expect(requests[1]).toMatchObject({
      session_id: 'session-1',
      expected_session_version: 1,
      current_candidate_id: 'candidate-2',
      intent_owner: expect.any(String),
      intent_generation: expect.any(Number),
    })
  })

  it('retries a failed autosave request once before succeeding', async () => {
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce(new Error('temporary outage'))
      .mockResolvedValueOnce(buildSavedWorkspaceResponse())

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 10 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(result.current.warning).toBeNull()
  })

  it('refreshes a draft conflict and preserves a newer local edit for a fresh version', async () => {
    vi.stubEnv('VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS', '25')
    const timeoutSpy = vi.spyOn(window, 'setTimeout')
    const authoritativeRefresh = createDeferred<CurationWorkspace>()
    const authoritativeWorkspace = buildWorkspace()
    authoritativeWorkspace.candidates[0] = {
      ...authoritativeWorkspace.candidates[0],
      draft: {
        ...authoritativeWorkspace.candidates[0].draft,
        version: 4,
        fields: authoritativeWorkspace.candidates[0].draft.fields.map((field) => ({
          ...field,
          value: 'TP53',
          seed_value: 'TP53',
        })),
      },
    }
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockImplementationOnce(
      () => authoritativeRefresh.promise,
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(buildWorkspace()) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1')
    })

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })
    await act(async () => {
      authoritativeRefresh.resolve(authoritativeWorkspace)
      await authoritativeRefresh.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.version).toBe(4)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA3',
        dirty: true,
      })
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(timeoutSpy).not.toHaveBeenCalledWith(expect.any(Function), 25)
    expect(result.current.autosave.hasConflicts).toBe(true)
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'BRCA3',
      serverValue: 'TP53',
      needsRefresh: false,
      persistenceKind: 'draft',
    })
    expect(result.current.autosave.warning).toContain('Keep my value or Discard my edit')

    // Generic flush MUST NOT resend an isolated conflicted field.
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    // Explicit confirmation sends the current preconditions and resolves the conflict.
    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce(
      buildSavedWorkspaceResponse({ value: 'BRCA3', version: 5 }),
    )
    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0]).toMatchObject({
      expected_version: 4,
      field_changes: [{ field_key: 'gene_symbol', value: 'BRCA3' }],
    })
    expect(result.current.autosave.hasConflicts).toBe(false)
  })

  it('blocks a stale draft resend while authoritative conflict refresh fails', async () => {
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValue(buildSavedWorkspaceResponse())
    serviceMocks.fetchCurationWorkspace.mockRejectedValue(new Error('refresh unavailable'))

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 10 }),
      { wrapper: createWrapper(buildWorkspace()) },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => {
      expect(result.current.warning).toContain('latest version could not be loaded')
    })

    // Generic flush never retries or resends a conflicted field.
    await act(async () => {
      expect(await result.current.flush()).toBe(false)
    })
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    // Explicit confirmation retries refresh first and still blocks when refresh fails.
    await act(async () => {
      expect(await result.current.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(false)
    })
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(result.current.isDirty).toBe(true)
    expect(result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)
  })

  it('uses an authoritative workspace replacement to unblock refresh while still requiring explicit draft confirmation', async () => {
    const authoritativeWorkspace = buildWorkspace()
    authoritativeWorkspace.candidates[0] = {
      ...authoritativeWorkspace.candidates[0],
      draft: {
        ...authoritativeWorkspace.candidates[0].draft,
        version: 4,
        fields: authoritativeWorkspace.candidates[0].draft.fields.map((field) => ({
          ...field,
          value: 'TP53',
          seed_value: 'TP53',
        })),
      },
    }
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce(buildSavedWorkspaceResponse({ value: 'BRCA2', version: 5 }))
    serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(
      new Error('refresh unavailable'),
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(buildWorkspace()) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => {
      expect(result.current.autosave.warning).toContain('latest version could not be loaded')
    })

    act(() => {
      result.current.context.setWorkspace(authoritativeWorkspace)
    })
    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.version).toBe(4)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA2',
        dirty: true,
      })
      expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'TP53',
        needsRefresh: false,
      })
    })
    // Generic flush must NOT auto-overwrite even after the authoritative version arrived.
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })

    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0]).toMatchObject({
      expected_version: 4,
      field_changes: [{ field_key: 'gene_symbol', value: 'BRCA2' }],
    })
  })

  it('refreshes an envelope conflict and isolates it until explicit confirmation with fresh preconditions', async () => {
    const initialWorkspace = buildEnvelopeWorkspace()
    const authoritativeRefresh = createDeferred<CurationWorkspace>()
    const authoritativeWorkspace = buildEnvelopeWorkspace()
    authoritativeWorkspace.candidates[0] = {
      ...authoritativeWorkspace.candidates[0],
      projection_ref: {
        ...authoritativeWorkspace.candidates[0].projection_ref!,
        envelope_revision: 9,
      },
      draft: {
        ...authoritativeWorkspace.candidates[0].draft,
        version: 9,
        fields: authoritativeWorkspace.candidates[0].draft.fields.map((field) => ({
          ...field,
          value: 'TP53',
          seed_value: 'TP53',
        })),
      },
    }
    serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockImplementationOnce(
      () => authoritativeRefresh.promise,
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(initialWorkspace) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1')
    })

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA3',
      })
    })
    await act(async () => {
      authoritativeRefresh.resolve(authoritativeWorkspace)
      await authoritativeRefresh.promise
    })

    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(9)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA3',
        dirty: true,
      })
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
    expect(result.current.autosave.warning).toContain('Keep my value or Discard my edit')
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'BRCA3',
      serverValue: 'TP53',
      needsRefresh: false,
      persistenceKind: 'envelope',
    })

    // Generic flush MUST NOT resend the conflicted field.
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)

    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
      buildEnvelopePatchResponse({
        workspace: authoritativeWorkspace,
        value: 'BRCA3',
        before: 'TP53',
        previousRevision: 9,
        envelopeRevision: 10,
      }),
    )
    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      expected_revision: 9,
      before: 'TP53',
      value: 'BRCA3',
    })
  })

  it('uses an authoritative workspace replacement to unblock refresh while still requiring explicit envelope confirmation', async () => {
    const initialWorkspace = buildEnvelopeWorkspace()
    const authoritativeWorkspace = buildEnvelopeWorkspace()
    authoritativeWorkspace.candidates[0] = {
      ...authoritativeWorkspace.candidates[0],
      projection_ref: {
        ...authoritativeWorkspace.candidates[0].projection_ref!,
        envelope_revision: 9,
      },
      draft: {
        ...authoritativeWorkspace.candidates[0].draft,
        version: 9,
        fields: authoritativeWorkspace.candidates[0].draft.fields.map((field) => ({
          ...field,
          value: 'TP53',
          seed_value: 'TP53',
        })),
      },
    }
    serviceMocks.patchCurationEnvelopeField
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce(
        buildEnvelopePatchResponse({
          workspace: authoritativeWorkspace,
          value: 'BRCA2',
          before: 'TP53',
          previousRevision: 9,
          envelopeRevision: 10,
        }),
      )
    serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(
      new Error('refresh unavailable'),
    )

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 10 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(initialWorkspace) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })
    await waitFor(() => {
      expect(result.current.autosave.warning).toContain('latest revision could not be loaded')
    })

    act(() => {
      result.current.context.setWorkspace(authoritativeWorkspace)
    })
    await waitFor(() => {
      expect(result.current.context.activeCandidate?.projection_ref?.envelope_revision).toBe(9)
      expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
        value: 'BRCA2',
        dirty: true,
      })
      expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'TP53',
        needsRefresh: false,
      })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)

    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })

    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      expected_revision: 9,
      before: 'TP53',
      value: 'BRCA2',
    })
  })

  it('uses the default two draft autosave attempts before preserving local changes', async () => {
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce(new Error('still unavailable'))
      .mockRejectedValueOnce(new Error('still unavailable'))
      .mockResolvedValue(buildSavedWorkspaceResponse())

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 10 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, AUTOSAVE_SETTLE_MS))
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(result.current.warning).toBe(
      'Autosave could not reach the server. Your draft changes remain local and can be retried.',
    )
    expect(result.current.isDirty).toBe(true)
  })

  it('uses the configured draft autosave attempt limit for transient failures', async () => {
    vi.stubEnv('VITE_AI_CURATION_DRAFT_AUTOSAVE_MAX_ATTEMPTS', '3')
    vi.stubEnv('VITE_AI_CURATION_DRAFT_AUTOSAVE_RETRY_DELAY_MS', '25')
    const timeoutSpy = vi.spyOn(window, 'setTimeout')
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce(new Error('temporarily unavailable'))
      .mockRejectedValueOnce(new Error('still temporarily unavailable'))
      .mockResolvedValueOnce(buildSavedWorkspaceResponse())

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 10 }),
      {
        wrapper: createWrapper(buildWorkspace()),
      },
    )

    act(() => {
      result.current.queueFieldChange({
        field_key: 'gene_symbol',
        value: 'BRCA2',
      })
    })

    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(3)
      expect(result.current.isDirty).toBe(false)
    })
    expect(result.current.warning).toBeNull()
    expect(timeoutSpy).toHaveBeenCalledWith(expect.any(Function), 25)
  })

  it('drops an edit the backend rejects instead of retrying it, and shows the backend\'s words', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(Object.assign(
      new Error("field_path 'gene' is a resolvable value; send its identity keys"),
      { status: 400 },
    ))
    serviceMocks.fetchCurationWorkspace.mockResolvedValue({
      ...envelopeWorkspace,
      candidates: [{
        ...envelopeWorkspace.candidates[0],
        projection_ref: { envelope_id: 'envelope-1', object_id: 'object-1', envelope_revision: 8 },
      }],
    })

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })

    expect(result.current.autosave.warning).toBe(
      "This change was not saved: field_path 'gene' is a resolvable value; send its identity keys",
    )
    // The workspace is refreshed: the rejected edit also moved the revision.
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1')
    await waitFor(() => {
      expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')
    })

    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
  })

  it('sends a direct envelope edit at the newest revision any candidate of the envelope carries', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    const [first] = envelopeWorkspace.candidates
    const second = {
      ...first!,
      candidate_id: 'candidate-2',
      projection_ref: { envelope_id: 'envelope-1', object_id: 'object-2', envelope_revision: 7 },
    }
    const workspace = { ...envelopeWorkspace, candidates: [first!, second] }
    serviceMocks.patchCurationEnvelopeField
      .mockResolvedValueOnce(buildEnvelopePatchResponse({
        workspace,
        value: 'GENE:2',
        before: 'BRCA1',
        previousRevision: 7,
        envelopeRevision: 8,
      }))
      .mockResolvedValueOnce({
        ...buildEnvelopePatchResponse({
          workspace,
          value: 'GENE:3',
          before: 'BRCA1',
          previousRevision: 8,
          envelopeRevision: 9,
        }),
        candidates: [],
      })
    // The reload after each accepted edit still shows candidate 2 at revision 7.
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(workspace) },
    )

    const edit = {
      fieldPath: 'subject.curie',
      operation: 'replace_identity' as const,
      before: { curie: null, name: null },
      value: { curie: 'GENE:2', name: 'abc-2' },
    }
    await act(async () => {
      await result.current.submitEnvelopeEdit('candidate-1', edit)
    })
    await act(async () => {
      await result.current.submitEnvelopeEdit('candidate-2', edit)
    })

    expect(serviceMocks.patchCurationEnvelopeField.mock.calls.map(([request]) => request)).toEqual([
      expect.objectContaining({ object_id: 'object-1', expected_revision: 7, operation: 'replace_identity' }),
      // Candidate 2 still carries revision 7; the envelope is at 8 after the first edit.
      expect.objectContaining({ object_id: 'object-2', expected_revision: 8, field_path: 'subject.curie' }),
    ])
    // Each accepted edit reloads the workspace, so rows and their warnings update.
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
  })

  it('submits candidate_key CV picker selections without manual before/value and uses the fetched revision', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce({
      accepted: true,
      envelope_id: 'envelope-1',
      previous_revision: 7,
      envelope_revision: 8,
      object_id: 'object-1',
      field_path: 'disease_relation.name',
      operation: 'replace_identity',
      projection_ref: {
        envelope_id: 'envelope-1',
        envelope_revision: 8,
        object_id: 'object-1',
        field_paths: ['disease_relation.name'],
      },
      candidates: [],
      validation_findings: [],
      errors: [],
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(envelopeWorkspace)

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    await act(async () => {
      await result.current.submitEnvelopeEdit(envelopeWorkspace.candidates[0]!.candidate_id, {
        fieldPath: 'disease_relation',
        operation: 'replace_identity',
        candidateKey: 'cand-key-implicated',
        expectedRevision: 7,
      })
    })

    const [request] = serviceMocks.patchCurationEnvelopeField.mock.calls[0]!
    expect(request).toEqual({
      session_id: 'session-1',
      envelope_id: 'envelope-1',
      expected_revision: 7,
      object_id: 'object-1',
      field_path: 'disease_relation',
      operation: 'replace_identity',
      candidate_key: 'cand-key-implicated',
    })
    expect('before' in request).toBe(false)
    expect('value' in request).toBe(false)
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1')
  })

  it('refreshes after a refused direct envelope edit and passes the backend\'s words on', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(Object.assign(
      new Error('Enter the name for a curator override.'),
      { status: 400 },
    ))
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(envelopeWorkspace)

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    await act(async () => {
      await expect(result.current.submitEnvelopeEdit(envelopeWorkspace.candidates[0]!.candidate_id, {
        fieldPath: 'subject.curie',
        operation: 'replace_identity',
        before: { curie: null },
        value: { curie: 'GENE:2' },
      })).rejects.toThrow('Enter the name for a curator override.')
    })
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1')
  })

  it('drops a profile edit its conformance rule rejects (422) instead of retrying it', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(Object.assign(
      new Error('Only an element of a list of resolvable values can be removed.'),
      { status: 422 },
    ))
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(envelopeWorkspace)

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    act(() => {
      result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await result.current.flush()).toBe(false)
    })
    expect(result.current.warning).toBe(
      'This change was not saved: Only an element of a list of resolvable values can be removed.',
    )
    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
  })

  it('drops an edit whose envelope reads as missing (404) instead of requeuing it', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockRejectedValue(Object.assign(
      new Error('Domain envelope envelope-1 not found'),
      { status: 404 },
    ))
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(envelopeWorkspace)

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    act(() => {
      result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await result.current.flush()).toBe(false)
    })
    expect(result.current.warning).toBe(
      'This change was not saved. The record or session is no longer available; refresh the page to see the current state.',
    )
    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
  })

  it('reports a saved direct edit as saved when only the reload after it fails', async () => {
    const envelopeWorkspace = buildEnvelopeWorkspace()
    serviceMocks.patchCurationEnvelopeField.mockResolvedValue(buildEnvelopePatchResponse({
      workspace: envelopeWorkspace,
      value: 'GENE:2',
      before: 'BRCA1',
      previousRevision: 7,
      envelopeRevision: 8,
    }))
    serviceMocks.fetchCurationWorkspace.mockRejectedValue(new Error('network down'))

    const { result } = renderHook(
      () => useAutosave({ debounceMs: 60_000 }),
      { wrapper: createWrapper(envelopeWorkspace) },
    )

    await act(async () => {
      await expect(result.current.submitEnvelopeEdit(envelopeWorkspace.candidates[0]!.candidate_id, {
        fieldPath: 'subject.curie',
        operation: 'replace_identity',
        before: { curie: null, name: null },
        value: { curie: 'GENE:2', name: 'abc-2' },
      })).resolves.toBeUndefined()
    })
    expect(result.current.warning).toBe(
      'Your change was saved, but the latest review could not be loaded. Reload the page to see it.',
    )
  })

  it('never resends or silently discards a conflicted field on record switch, beforeunload, or unmount (draft & envelope)', async () => {
    // 1) Draft path with two candidates
    const draftWorkspace = buildWorkspace()
    draftWorkspace.candidates.push({
      ...draftWorkspace.candidates[0],
      candidate_id: 'candidate-2',
      draft: {
        ...draftWorkspace.candidates[0].draft,
        draft_id: 'draft-2',
        candidate_id: 'candidate-2',
      },
    })
    const authoritativeDraftWorkspace: CurationWorkspace = {
      ...draftWorkspace,
      candidates: [
        {
          ...draftWorkspace.candidates[0],
          draft: {
            ...draftWorkspace.candidates[0].draft,
            version: 4,
            fields: draftWorkspace.candidates[0].draft.fields.map((field) => ({
              ...field,
              value: 'TP53',
              seed_value: 'TP53',
            })),
          },
        },
        draftWorkspace.candidates[1],
      ],
    }
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(authoritativeDraftWorkspace)

    const draftHook = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(draftWorkspace) },
    )

    act(() => {
      draftHook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await draftHook.result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(draftHook.result.current.autosave.hasConflicts).toBe(true)

    // Switch records -> MUST NOT resend or discard the conflicted draft edit
    act(() => {
      draftHook.result.current.context.setActiveCandidate('candidate-2')
    })
    await act(async () => {
      await Promise.resolve()
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(draftHook.result.current.context.workspace.candidates[0]?.draft.fields[0]?.value).toBe('BRCA2')

    // beforeunload & unmount -> MUST NOT resend conflicted draft edit
    act(() => {
      window.dispatchEvent(new Event('beforeunload'))
    })
    draftHook.unmount()
    await act(async () => {
      await Promise.resolve()
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    // 2) Envelope path with two candidates
    const envWorkspace = buildEnvelopeWorkspace()
    envWorkspace.candidates.push({
      ...envWorkspace.candidates[0],
      candidate_id: 'candidate-2',
      projection_ref: {
        envelope_id: 'envelope-1',
        object_id: 'object-2',
        envelope_revision: 7,
      },
      draft: {
        ...envWorkspace.candidates[0].draft,
        draft_id: 'draft-2',
        candidate_id: 'candidate-2',
      },
    })
    const authoritativeEnvWorkspace: CurationWorkspace = {
      ...envWorkspace,
      candidates: [
        {
          ...envWorkspace.candidates[0],
          projection_ref: {
            ...envWorkspace.candidates[0].projection_ref!,
            envelope_revision: 9,
          },
          draft: {
            ...envWorkspace.candidates[0].draft,
            version: 9,
            fields: envWorkspace.candidates[0].draft.fields.map((field) => ({
              ...field,
              value: 'TP53',
              seed_value: 'TP53',
            })),
          },
        },
        envWorkspace.candidates[1],
      ],
    }
    serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(authoritativeEnvWorkspace)

    const envHook = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(envWorkspace) },
    )

    act(() => {
      envHook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await envHook.result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)

    // Record switch, beforeunload, and unmount MUST NOT resend or discard the conflicted envelope edit
    act(() => {
      envHook.result.current.context.setActiveCandidate('candidate-2')
    })
    act(() => {
      window.dispatchEvent(new Event('beforeunload'))
    })
    envHook.unmount()
    await act(async () => {
      await Promise.resolve()
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
  })

  it('isolates only the competing field in partial queues so non-overlapping edits continue to save (envelope & draft)', async () => {
    const envWorkspace = buildEnvelopeWorkspace()
    const notesField = {
      ...envWorkspace.candidates[0].draft.fields[0],
      field_key: 'notes',
      label: 'Notes',
      value: 'initial note',
      seed_value: 'initial note',
      order: 1,
      metadata: { source_field_path: 'notes' },
    }
    envWorkspace.candidates[0] = {
      ...envWorkspace.candidates[0],
      draft: {
        ...envWorkspace.candidates[0].draft,
        fields: [...envWorkspace.candidates[0].draft.fields, notesField],
      },
    }

    const authoritativeEnvWorkspace: CurationWorkspace = {
      ...envWorkspace,
      candidates: [
        {
          ...envWorkspace.candidates[0],
          projection_ref: {
            ...envWorkspace.candidates[0].projection_ref!,
            envelope_revision: 9,
          },
          draft: {
            ...envWorkspace.candidates[0].draft,
            version: 9,
            fields: [
              {
                ...envWorkspace.candidates[0].draft.fields[0],
                value: 'TP53',
                seed_value: 'TP53',
              },
              notesField,
            ],
          },
        },
      ],
    }

    // First patch (gene_symbol) hits 409; after refresh, non-overlapping 'notes' saves cleanly at rev 9 -> 10!
    serviceMocks.patchCurationEnvelopeField
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce({
        ...buildEnvelopePatchResponse({
          workspace: authoritativeEnvWorkspace,
          value: 'TP53',
          before: 'initial note',
          previousRevision: 9,
          envelopeRevision: 10,
        }),
        candidates: [
          {
            ...authoritativeEnvWorkspace.candidates[0],
            projection_ref: {
              ...authoritativeEnvWorkspace.candidates[0].projection_ref!,
              envelope_revision: 10,
            },
            draft: {
              ...authoritativeEnvWorkspace.candidates[0].draft,
              version: 10,
              fields: [
                authoritativeEnvWorkspace.candidates[0].draft.fields[0],
                { ...notesField, value: 'updated note', dirty: true },
              ],
            },
          },
        ],
      })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(authoritativeEnvWorkspace)

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(envWorkspace) },
    )

    act(() => {
      result.current.autosave.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'BRCA2' },
        { field_key: 'notes', value: 'updated note' },
      ])
    })

    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })

    // Outbound PATCH #1 was gene_symbol (409); outbound PATCH #2 was non-overlapping notes (succeeded at rev 9)!
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[0]?.[0]).toMatchObject({
      field_path: 'gene.symbol',
      expected_revision: 7,
      before: 'BRCA1',
      value: 'BRCA2',
    })
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      field_path: 'notes',
      expected_revision: 9,
      before: 'initial note',
      value: 'updated note',
    })

    // gene_symbol remains isolated with updated rev 10 & before='TP53', while notes is saved & clean!
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'BRCA2',
      serverValue: 'TP53',
      needsRefresh: false,
    })
    expect(result.current.autosave.isFieldPendingOrConflicted('candidate-1', 'notes')).toBe(false)
    expect(result.current.context.activeCandidate?.draft.fields[0]?.value).toBe('BRCA2')
    expect(result.current.context.activeCandidate?.draft.fields[1]?.value).toBe('updated note')

    // Explicitly confirming gene_symbol now uses the newest rev 10 (after notes saved!) and before='TP53'.
    serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
      buildEnvelopePatchResponse({
        workspace: authoritativeEnvWorkspace,
        value: 'BRCA2',
        before: 'TP53',
        previousRevision: 10,
        envelopeRevision: 11,
      }),
    )
    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(3)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[2]?.[0]).toMatchObject({
      field_path: 'gene.symbol',
      expected_revision: 10,
      before: 'TP53',
      value: 'BRCA2',
    })
  })

  it('requires a new explicit decision on repeated 409 conflict and restores server value on discard', async () => {
    const initialWorkspace = buildEnvelopeWorkspace()
    const rev9Workspace: CurationWorkspace = {
      ...initialWorkspace,
      candidates: [
        {
          ...initialWorkspace.candidates[0],
          projection_ref: { ...initialWorkspace.candidates[0].projection_ref!, envelope_revision: 9 },
          draft: {
            ...initialWorkspace.candidates[0].draft,
            version: 9,
            fields: initialWorkspace.candidates[0].draft.fields.map((field) => ({
              ...field,
              value: 'TP53',
              seed_value: 'TP53',
              dirty: false,
            })),
          },
        },
      ],
    }
    const rev10Workspace: CurationWorkspace = {
      ...initialWorkspace,
      candidates: [
        {
          ...initialWorkspace.candidates[0],
          projection_ref: { ...initialWorkspace.candidates[0].projection_ref!, envelope_revision: 10 },
          draft: {
            ...initialWorkspace.candidates[0].draft,
            version: 10,
            fields: initialWorkspace.candidates[0].draft.fields.map((field) => ({
              ...field,
              value: 'EGFR',
              seed_value: 'EGFR',
              dirty: false,
            })),
          },
        },
      ],
    }

    serviceMocks.patchCurationEnvelopeField
      .mockRejectedValueOnce({ status: 409 })
      .mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(rev9Workspace)
      .mockResolvedValueOnce(rev10Workspace)

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(initialWorkspace) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BRCA2' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'TP53',
      localValue: 'BRCA2',
    })

    // First explicit confirmation hits a SECOND 409 (server moved to 'EGFR' at rev 10)
    await act(async () => {
      expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(false)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      expected_revision: 9,
      before: 'TP53',
      value: 'BRCA2',
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'EGFR',
      localValue: 'BRCA2',
      needsRefresh: false,
    })

    // Generic flush STILL cannot resend after the repeated conflict.
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)

    // Explicit discard restores the latest server value ('EGFR') with zero outbound PATCHes!
    await act(async () => {
      expect(await result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(result.current.autosave.hasConflicts).toBe(false)
    expect(result.current.context.activeCandidate?.draft.fields[0]).toMatchObject({
      value: 'EGFR',
      dirty: false,
    })
  })

  function withNotesField(workspace: CurationWorkspace, notesValue = 'Initial note'): CurationWorkspace {
    return {
      ...workspace,
      candidates: workspace.candidates.map((candidate) => ({
        ...candidate,
        draft: {
          ...candidate.draft,
          fields: [
            ...candidate.draft.fields,
            {
              field_key: 'notes',
              label: 'Notes',
              value: notesValue,
              seed_value: notesValue,
              order: 1,
              required: false,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              metadata: { field_path: 'gene.notes' },
            },
          ],
        },
      })),
    }
  }

  it('never turns concurrent Retry refresh / confirmFieldConflict calls while needsRefresh=true into an overwrite (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const initialWorkspace: CurationWorkspace = {
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: 1 } }
              : {}),
            draft: { ...base.candidates[0].draft, version: 1 },
          },
        ],
      }
      const refreshedWorkspace: CurationWorkspace = {
        ...initialWorkspace,
        candidates: [
          {
            ...initialWorkspace.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...initialWorkspace.candidates[0].projection_ref!, envelope_revision: 2 } }
              : {}),
            draft: {
              ...initialWorkspace.candidates[0].draft,
              version: 2,
              fields: initialWorkspace.candidates[0].draft.fields.map((field) =>
                field.field_key === 'gene_symbol' ? { ...field, value: 'SERVER_VAL' } : field,
              ),
            },
          },
        ],
      }

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValue({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue({ status: 409 })
      }
      const secondRead = createDeferred<CurationWorkspace>()
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => secondRead.promise)
        .mockResolvedValue(refreshedWorkspace)

      const { result, unmount } = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(initialWorkspace),
      })

      act(() => {
        result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
      })
      await act(async () => {
        expect(await result.current.flush()).toBe(false)
      })
      expect(result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      // Fire TWO overlapping calls while needsRefresh is true (simulating double-click on Retry refresh).
      let firstPromise: Promise<boolean>
      let secondPromise: Promise<boolean>
      act(() => {
        firstPromise = result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
        secondPromise = result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await act(async () => {
        secondRead.resolve(refreshedWorkspace)
        expect(await firstPromise!).toBe(false)
        expect(await secondPromise!).toBe(false)
      })

      // MUST NOT have sent a second write request!
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }
      expect(result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'SERVER_VAL',
        needsRefresh: false,
      })
      unmount()
    }
  })

  it('never returns a repeated-409 field to automatic saving after a failed refresh and external workspace sync (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, value: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((field) =>
                field.field_key === 'gene_symbol' ? { ...field, value } : field,
              ),
            },
          },
        ],
      })

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(makeWs(2, 'REMOTE_1'))
        .mockRejectedValueOnce(new Error('offline'))

      const { result, unmount } = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(makeWs(1, 'BRCA1')) },
      )

      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
      })
      await act(async () => {
        expect(await result.current.autosave.flush()).toBe(false)
      })
      // Repeated 409 on explicit confirmation, followed by failed refresh.
      await act(async () => {
        expect(await result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(false)
      })
      expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      // External workspace replacement arrives at newer version 3 with previous serverValue ('REMOTE_1').
      act(() => {
        result.current.context.setWorkspace(makeWs(3, 'REMOTE_1'))
      })
      expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'REMOTE_1',
        needsRefresh: false,
      })

      // Generic flush MUST STILL NOT auto-send it!
      await act(async () => {
        expect(await result.current.autosave.flush()).toBe(false)
      })
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
      }
      unmount()
    }
  })

  it('prevents external workspace replacement from bypassing draft concurrency protection', async () => {
    const base = buildWorkspace()
    const v1: CurationWorkspace = {
      ...base,
      candidates: [{ ...base.candidates[0], draft: { ...base.candidates[0].draft, version: 1 } }],
    }
    const v2Competing: CurationWorkspace = {
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          draft: {
            ...base.candidates[0].draft,
            version: 2,
            fields: base.candidates[0].draft.fields.map((field) =>
              field.field_key === 'gene_symbol' ? { ...field, value: 'OTHER_CURATOR' } : field,
            ),
          },
        },
      ],
    }

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(v1) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
    })
    // Parent replaces workspace externally with v2 containing another curator's change to gene_symbol.
    act(() => {
      result.current.context.setWorkspace(v2Competing)
    })

    // Conflict must be isolated immediately and flush() MUST NOT send expected_version: 2!
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'OTHER_CURATOR',
      localValue: 'LOCAL_VAL',
      needsRefresh: false,
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).not.toHaveBeenCalled()
  })

  it('reconciles another candidate conflict against the untouched authoritative snapshot when refreshing a sibling candidate', async () => {
    const base = buildWorkspace()
    const makePair = (
      v1: number,
      v2: number,
      val1: string,
      val2: string,
    ): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          candidate_id: 'candidate-1',
          draft: {
            ...base.candidates[0].draft,
            draft_id: 'draft-1',
            version: v1,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: val1 } : f,
            ),
          },
        },
        {
          ...base.candidates[0],
          candidate_id: 'candidate-2',
          draft: {
            ...base.candidates[0].draft,
            draft_id: 'draft-2',
            version: v2,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: val2 } : f,
            ),
          },
        },
      ],
    })

    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue({ status: 409 })
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(makePair(2, 1, 'REMOTE_A1', 'BRCA1'))
      .mockResolvedValueOnce(makePair(3, 2, 'REMOTE_A2', 'REMOTE_B2'))

    const { result } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(makePair(1, 1, 'BRCA1', 'BRCA1')) },
    )

    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.serverValue).toBe('REMOTE_A1')

    // Switch to candidate-2, hit 409, and refresh (which ALSO advances candidate-1 to v3 / REMOTE_A2).
    act(() => {
      result.current.context.setActiveCandidate('candidate-2')
    })
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_B' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })

    // Candidate-1's serverValue MUST be 'REMOTE_A2', NOT corrupted to 'LOCAL_A'!
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'REMOTE_A2',
      localValue: 'LOCAL_A',
    })
    await act(async () => {
      expect(await result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(result.current.context.workspace.candidates[0].draft.fields[0].value).toBe('REMOTE_A2')
  })

  it('guards beforeunload, preserves conflict ownership across cached-workspace remounts, and isolates sessions on session switch', async () => {
    const base = buildWorkspace()
    const v1: CurationWorkspace = {
      ...base,
      candidates: [{ ...base.candidates[0], draft: { ...base.candidates[0].draft, version: 1 } }],
    }
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            fields: v1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_VAL' } : f,
            ),
          },
        },
      ],
    }

    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

    const sharedQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { result, unmount } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(v1, sharedQueryClient) },
    )

    // No conflict yet -> beforeunload is NOT prevented.
    const cleanUnload = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(cleanUnload)
    expect(cleanUnload.defaultPrevented).toBe(false)

    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })

    // Unresolved conflict -> beforeunload IS prevented.
    const dirtyUnload = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(dirtyUnload)
    expect(dirtyUnload.defaultPrevented).toBe(true)

    // Capture the cached workspace object before unmount and remount with the shared QueryClient.
    const cachedWorkspace = result.current.context.workspace
    unmount()

    const remounted = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(cachedWorkspace, sharedQueryClient) },
    )
    expect(remounted.result.current.autosave.hasConflicts).toBe(true)
    expect(remounted.result.current.autosave.hasPendingEdits).toBe(true)
    expect(
      remounted.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol'),
    ).toMatchObject({ serverValue: 'REMOTE_VAL', localValue: 'LOCAL_VAL' })

    // Switching to a different session in the same hook instance clears old session's conflict.
    const freshSessionBase = buildWorkspace()
    const otherSessionWorkspace: CurationWorkspace = {
      ...freshSessionBase,
      session: { ...freshSessionBase.session, session_id: 'session-2' },
    }
    act(() => {
      remounted.result.current.context.setWorkspace(otherSessionWorkspace)
    })
    expect(remounted.result.current.autosave.hasConflicts).toBe(false)
    await act(async () => {
      expect(await remounted.result.current.autosave.flush()).toBe(true)
    })
    remounted.unmount()
  })

  it('saves non-overlapping edits immediately in mixed draft queues and during failed-refresh recovery, and bounds competing retry loops', async () => {
    // 1. Mixed draft queue: gene_symbol conflicts while notes is non-overlapping -> notes saves immediately!
    const v1 = withNotesField(buildWorkspace())
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            fields: v1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'SERVER_GENE' } : f,
            ),
          },
        },
      ],
    }
    const v3NotesSaved = {
      ...v2.candidates[0],
      draft: {
        ...v2.candidates[0].draft,
        version: 3,
        fields: v2.candidates[0].draft.fields.map((f) =>
          f.field_key === 'notes' ? { ...f, value: 'LOCAL_NOTE' } : f,
        ),
      },
    }

    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce({ candidate: v3NotesSaved, draft: v3NotesSaved.draft, action_log_entry: null })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

    const mixedHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(v1),
    })
    act(() => {
      mixedHook.result.current.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'LOCAL_GENE' },
        { field_key: 'notes', value: 'LOCAL_NOTE' },
      ])
    })
    await act(async () => {
      expect(await mixedHook.result.current.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0].field_changes).toEqual([
      { field_key: 'notes', value: 'LOCAL_NOTE' },
    ])
    expect(mixedHook.result.current.isFieldPendingOrConflicted('candidate-1', 'notes')).toBe(false)
    expect(mixedHook.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'SERVER_GENE',
      localValue: 'LOCAL_GENE',
    })
    mixedHook.unmount()

    // 2. Failed-refresh recovery on a mixed queue does NOT force unchanged sibling fields to require confirmation.
    vi.clearAllMocks()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce({ candidate: v3NotesSaved, draft: v3NotesSaved.draft, action_log_entry: null })
    serviceMocks.fetchCurationWorkspace
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(v2)

    const recoveryHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(v1),
    })
    act(() => {
      recoveryHook.result.current.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'LOCAL_GENE' },
        { field_key: 'notes', value: 'LOCAL_NOTE' },
      ])
    })
    await act(async () => {
      expect(await recoveryHook.result.current.flush()).toBe(false)
    })
    await act(async () => {
      expect(await recoveryHook.result.current.refreshFieldConflict('candidate-1', 'gene_symbol')).toBe(false)
    })
    expect(recoveryHook.result.current.fieldConflicts).toHaveLength(1)
    expect(recoveryHook.result.current.fieldConflicts[0]?.fieldKey).toBe('gene_symbol')
    expect(recoveryHook.result.current.isFieldPendingOrConflicted('candidate-1', 'notes')).toBe(false)
    recoveryHook.unmount()

    // 3. Continually advancing non-overlapping 409s stop after maxAttempts (default 2), not unbounded recursion.
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const b = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeNonOverlapping = (version: number): CurationWorkspace => ({
        ...b,
        candidates: [
          {
            ...b.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...b.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...b.candidates[0].draft,
              version,
              fields: b.candidates[0].draft.fields.map((f) =>
                f.field_key === 'notes' ? { ...f, value: `OTHER_${version}` } : f,
              ),
            },
          },
        ],
      })
      let writes = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          writes += 1
          throw { status: 409 }
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          writes += 1
          throw { status: 409 }
        })
      }
      serviceMocks.fetchCurationWorkspace.mockImplementation(async () =>
        makeNonOverlapping(writes + 1),
      )

      const loopHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(makeNonOverlapping(1)),
      })
      act(() => {
        loopHook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE' })
      })
      await act(async () => {
        expect(await loopHook.result.current.flush()).toBe(false)
      })
      expect(writes).toBe(2)
      loopHook.unmount()
    }
  })

  it('preserves envelope conflict on rejected 422 confirmation and reconciles remaining conflicts on needsRefresh discard', async () => {
    // 1. Rejected 422 during envelope confirmFieldConflict must NOT delete the conflict or lose the held edit!
    const baseEnv = buildEnvelopeWorkspace({})
    const rev1: CurationWorkspace = {
      ...baseEnv,
      candidates: [
        {
          ...baseEnv.candidates[0],
          projection_ref: { ...baseEnv.candidates[0].projection_ref!, envelope_revision: 1 },
          draft: { ...baseEnv.candidates[0].draft, version: 1 },
        },
      ],
    }
    const rev2: CurationWorkspace = {
      ...rev1,
      candidates: [
        {
          ...rev1.candidates[0],
          projection_ref: { ...rev1.candidates[0].projection_ref!, envelope_revision: 2 },
          draft: {
            ...rev1.candidates[0].draft,
            version: 2,
            fields: rev1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_VAL' } : f,
            ),
          },
        },
      ],
    }

    serviceMocks.patchCurationEnvelopeField
      .mockRejectedValueOnce({ status: 409 })
      .mockRejectedValueOnce(Object.assign(new Error('invalid symbol'), { status: 422 }))
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(rev2)

    const rejectHook = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(rev1) },
    )
    act(() => {
      rejectHook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_VAL' })
    })
    await act(async () => {
      expect(await rejectHook.result.current.autosave.flush()).toBe(false)
    })
    await act(async () => {
      expect(await rejectHook.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(false)
    })
    expect(rejectHook.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'BAD_VAL',
      serverValue: 'REMOTE_VAL',
    })
    expect(rejectHook.result.current.autosave.hasPendingEdits).toBe(true)
    expect(rejectHook.result.current.autosave.warning).toContain('invalid symbol')
    expect(rejectHook.result.current.context.activeCandidate?.draft.fields[0].value).toBe('BAD_VAL')
    rejectHook.unmount()

    // 2. Discarding fieldA (needsRefresh=true) reconciles remaining fieldB against fetched v5 so Keep never overwrites unseen 'EGFR'.
    vi.clearAllMocks()
    const baseDraft = withNotesField(buildWorkspace())
    const makeDraftWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...baseDraft,
      candidates: [
        {
          ...baseDraft.candidates[0],
          draft: {
            ...baseDraft.candidates[0].draft,
            version,
            fields: baseDraft.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue({ status: 409 })
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(makeDraftWs(4, 'TP53', 'Initial note'))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(makeDraftWs(5, 'EGFR', 'Server note'))

    const discardHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(makeDraftWs(3, 'BRCA1', 'Initial note')),
    })
    act(() => {
      discardHook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE' })
    })
    await act(async () => {
      expect(await discardHook.result.current.flush()).toBe(false)
    })
    expect(discardHook.result.current.getFieldConflict('candidate-1', 'gene_symbol')?.serverValue).toBe('TP53')

    // Now edit notes -> 409 -> refresh fails (notes has needsRefresh=true).
    act(() => {
      discardHook.result.current.queueFieldChange({ field_key: 'notes', value: 'LOCAL_NOTE' })
    })
    await act(async () => {
      expect(await discardHook.result.current.flush()).toBe(false)
    })
    expect(discardHook.result.current.getFieldConflict('candidate-1', 'notes')?.needsRefresh).toBe(true)

    // Discard notes -> fetches v5 where gene_symbol is now 'EGFR' -> gene_symbol conflict MUST update to 'EGFR'!
    await act(async () => {
      expect(await discardHook.result.current.discardFieldConflict('candidate-1', 'notes')).toBe(true)
    })
    expect(discardHook.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'EGFR',
      localValue: 'LOCAL_GENE',
      needsRefresh: false,
    })
    discardHook.unmount()
  })

  it('reconciles pre-existing pending edits before merging recovered non-overlapping conflict edits (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const v1Base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...v1Base,
        candidates: [
          {
            ...v1Base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...v1Base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...v1Base.candidates[0].draft,
              version,
              fields: v1Base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      // Server moved to v2 where gene_symbol is STILL 'BRCA1' (non-overlapping!)
      // while notes changed to 'REMOTE_NOTE' (competing with queued Field B!).
      const v2 = makeWs(2, 'BRCA1', 'REMOTE_NOTE')
      const v3 = makeWs(3, 'LOCAL_GENE', 'REMOTE_NOTE')
      const firstWrite = createDeferred<never>()

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockImplementationOnce(() => firstWrite.promise)
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'LOCAL_GENE',
              before: 'BRCA1',
              previousRevision: 2,
              envelopeRevision: 3,
            }),
          )
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockImplementationOnce(() => firstWrite.promise)
          .mockResolvedValueOnce({
            candidate: v3.candidates[0],
            draft: v3.candidates[0].draft,
            action_log_entry: null,
          })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      const { result, unmount } = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(v1),
      })

      // Queue Field A (gene_symbol) and start flushing it (in flight).
      act(() => {
        result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE' })
      })
      let flushPromise: Promise<boolean>
      act(() => {
        flushPromise = result.current.flush()
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
        }
      })
      // While Field A's write is in flight, queue competing Field B (notes).
      act(() => {
        result.current.queueFieldChange({ field_key: 'notes', value: 'LOCAL_NOTE' })
      })

      await act(async () => {
        firstWrite.reject({ status: 409 })
        expect(await flushPromise!).toBe(false)
      })

      // Field A (unchanged on server) saved cleanly at v2 -> v3, while Field B
      // MUST have been isolated as a conflict (NEVER overwritten onto 'REMOTE_NOTE')!
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
        expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
          field_path: 'gene.symbol',
          expected_revision: 2,
          value: 'LOCAL_GENE',
        })
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
        expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0].field_changes).toEqual([
          { field_key: 'gene_symbol', value: 'LOCAL_GENE' },
        ])
      }
      expect(result.current.getFieldConflict('candidate-1', 'notes')).toMatchObject({
        localValue: 'LOCAL_NOTE',
        serverValue: 'REMOTE_NOTE',
        needsRefresh: false,
      })
      expect(result.current.isFieldPendingOrConflicted('candidate-1', 'gene_symbol')).toBe(false)
      unmount()
    }
  })

  it('never reads optimistic values as serverValue under replaceEqualDeep cloning and scopes per-candidate reconciliation', async () => {
    const base = withNotesField(buildWorkspace())
    const secondCandidate = {
      ...base.candidates[0],
      candidate_id: 'candidate-2',
      draft: {
        ...base.candidates[0].draft,
        draft_id: 'draft-2',
        candidate_id: 'candidate-2',
        version: 1,
        fields: base.candidates[0].draft.fields.map((f) => ({ ...f })),
      },
    }
    const v1: CurationWorkspace = {
      ...base,
      candidates: [base.candidates[0], secondCandidate],
    }

    // Wrapper that structurally clones every committed workspace (mimicking React Query replaceEqualDeep).
    function createCloningWrapper(initial: CurationWorkspace) {
      return function Wrapper({ children }: { children: ReactNode }) {
        const [workspace, setWorkspaceState] = useState(initial)
        const [activeCandidateId, setActiveCandidateId] = useState<string | null>(
          initial.active_candidate_id ?? initial.candidates[0]?.candidate_id ?? null,
        )
        const setWorkspace = useCallback(
          (next: CurationWorkspace | ((current: CurationWorkspace) => CurationWorkspace)) => {
            setWorkspaceState((current) => {
              const resolved = typeof next === 'function' ? next(current) : next
              return structuredClone(resolved)
            })
          },
          [],
        )
        const setActiveCandidate = useCallback((candidateId: string | null) => {
          setActiveCandidateId(candidateId)
        }, [])
        const value = useMemo(
          () => ({
            workspace,
            session: workspace.session,
            candidates: workspace.candidates,
            activeCandidateId,
            activeCandidate:
              workspace.candidates.find((c) => c.candidate_id === activeCandidateId) ?? null,
            setActiveCandidate,
            setWorkspace,
          }),
          [activeCandidateId, setActiveCandidate, setWorkspace, workspace],
        )
        const [queryClient] = useState(
          () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
        )
        return (
          <QueryClientProvider client={queryClient}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }
    }

    const v2Candidate1Saved = {
      ...v1.candidates[0],
      draft: {
        ...v1.candidates[0].draft,
        version: 2,
        fields: v1.candidates[0].draft.fields.map((f) =>
          f.field_key === 'gene_symbol'
            ? { ...f, value: 'REMOTE_GENE' }
            : f.field_key === 'notes'
              ? { ...f, value: 'LOCAL_NOTE' }
              : f,
        ),
      },
    }

    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 }) // candidate-1 gene_symbol 409
      .mockRejectedValueOnce({ status: 409 }) // candidate-2 gene_symbol 409
      .mockResolvedValueOnce({
        candidate: v2Candidate1Saved,
        draft: v2Candidate1Saved.draft,
        action_log_entry: null,
      })
    serviceMocks.fetchCurationWorkspace
      .mockRejectedValueOnce(new Error('offline-1'))
      .mockRejectedValueOnce(new Error('offline-2'))

    const { result, unmount } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createCloningWrapper(v1) },
    )

    // Create needsRefresh=true conflict on candidate-1 gene_symbol.
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE_1' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

    // Switch to candidate-2 and create needsRefresh=true conflict there too.
    act(() => {
      result.current.context.setActiveCandidate('candidate-2')
    })
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE_2' })
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-2', 'gene_symbol')?.needsRefresh).toBe(true)

    // Switch back to candidate-1 and save unrelated notes field -> server returns v2 with REMOTE_GENE!
    act(() => {
      result.current.context.setActiveCandidate('candidate-1')
    })
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'LOCAL_NOTE' })
    })
    await act(async () => {
      await result.current.autosave.flush()
    })

    // candidate-1 gene_symbol MUST reconcile to 'REMOTE_GENE' (NEVER optimistic 'LOCAL_GENE_1'!)
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'LOCAL_GENE_1',
      serverValue: 'REMOTE_GENE',
      needsRefresh: false,
    })
    // candidate-2 was NOT part of candidate-1's save response -> MUST still need refresh!
    expect(result.current.autosave.getFieldConflict('candidate-2', 'gene_symbol')).toMatchObject({
      localValue: 'LOCAL_GENE_2',
      needsRefresh: true,
    })
    unmount()
  })

  it('drops discarded field even if external workspace moves it to pending mid-GET, and flushes recovered siblings', async () => {
    const base = withNotesField(buildWorkspace())
    const v1 = base
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            // Both fields unchanged on server at v2 -> external workspace promotes both to pending!
            fields: v1.candidates[0].draft.fields.map((f) => ({ ...f })),
          },
        },
      ],
    }
    const v3NotesOnly = {
      ...v2.candidates[0],
      draft: {
        ...v2.candidates[0].draft,
        version: 3,
        fields: v2.candidates[0].draft.fields.map((f) =>
          f.field_key === 'notes' ? { ...f, value: 'LOCAL_NOTE' } : f,
        ),
      },
    }

    const discardGet = createDeferred<CurationWorkspace>()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce({
        candidate: v3NotesOnly,
        draft: v3NotesOnly.draft,
        action_log_entry: null,
      })
    serviceMocks.fetchCurationWorkspace
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementationOnce(() => discardGet.promise)

    const { result, unmount } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(v1) },
    )

    act(() => {
      result.current.autosave.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'DISCARDED_GENE' },
        { field_key: 'notes', value: 'LOCAL_NOTE' },
      ])
    })
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

    // Start discarding gene_symbol (GET is in flight).
    let discardPromise: Promise<boolean>
    act(() => {
      discardPromise = result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
    })

    // Mid-GET, an external workspace replacement arrives and promotes gene_symbol & notes to pending!
    act(() => {
      result.current.context.setWorkspace(v2)
    })

    await act(async () => {
      discardGet.resolve(v2)
      expect(await discardPromise!).toBe(true)
    })

    // Discard MUST have flushed ONLY sibling 'notes' and NEVER sent 'DISCARDED_GENE'!
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0].field_changes).toEqual([
      { field_key: 'notes', value: 'LOCAL_NOTE' },
    ])
    await act(async () => {
      expect(await result.current.autosave.flush()).toBe(true)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')
    unmount()
  })

  it('rejects a second concurrent Keep after repeated 409 even when serverValue is unchanged', async () => {
    const v1 = buildWorkspace()
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            fields: v1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_VAL' } : f,
            ),
          },
        },
      ],
    }
    // v3 advances version (e.g. another field changed) while gene_symbol stays 'REMOTE_VAL'.
    const v3: CurationWorkspace = {
      ...v2,
      candidates: [
        {
          ...v2.candidates[0],
          draft: { ...v2.candidates[0].draft, version: 3 },
        },
      ],
    }

    const firstConfirmWrite = createDeferred<never>()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockImplementationOnce(() => firstConfirmWrite.promise)
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(v2)
      .mockResolvedValueOnce(v3)

    const { result, unmount } = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(v1),
    })

    act(() => {
      result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
    })
    await act(async () => {
      expect(await result.current.flush()).toBe(false)
    })

    // Fire TWO concurrent Keep calls; #1 hits repeated 409 and refreshes to v3 (same serverValue).
    let keep1: Promise<boolean>
    let keep2: Promise<boolean>
    act(() => {
      keep1 = result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
      keep2 = result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
    })
    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    })
    await act(async () => {
      firstConfirmWrite.reject({ status: 409 })
      expect(await keep1!).toBe(false)
      expect(await keep2!).toBe(false)
    })

    // Only 1 initial 409 + 1 confirm 409 = 2 writes total; keep2 MUST NOT send a 3rd write!
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
    expect(result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      serverValue: 'REMOTE_VAL',
      localValue: 'LOCAL_VAL',
      needsRefresh: false,
    })
    unmount()
  })

  it('preserves authoritative conflict across unmount during refresh and remount inside QueryClientProvider', async () => {
    const queryClient = new QueryClient()
    const v1 = buildWorkspace()
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            fields: v1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_VAL' } : f,
            ),
          },
        },
      ],
    }

    function createQueryWrapper(initial: CurationWorkspace) {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={queryClient}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }

    const refreshGet = createDeferred<CurationWorkspace>()
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => refreshGet.promise)

    const first = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(v1),
    })

    act(() => {
      first.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
    })
    let flushPromise: Promise<boolean>
    act(() => {
      flushPromise = first.result.current.flush()
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    })

    // Unmount while conflict refresh GET is still in flight, then resolve GET to v2.
    first.unmount()
    await act(async () => {
      refreshGet.resolve(v2)
      await flushPromise!
    })

    // Remounting with stale cached v1 MUST NOT regress serverValue from 'REMOTE_VAL' back to 'BRCA1'!
    const remountedStale = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v1)),
    })
    expect(remountedStale.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'LOCAL_VAL',
      serverValue: 'REMOTE_VAL',
      needsRefresh: false,
    })
    remountedStale.unmount()

    // Remounting with a fresh v2 workspace object inside the same QueryClient also preserves conflict!
    const remountedFresh = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v2)),
    })
    expect(remountedFresh.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'LOCAL_VAL',
      serverValue: 'REMOTE_VAL',
      needsRefresh: false,
    })
    remountedFresh.unmount()
  })

  it('never lets an older 409 response revert a newer same-field edit already isolated by external replacement', async () => {
    const v1 = buildWorkspace()
    const v2: CurationWorkspace = {
      ...v1,
      candidates: [
        {
          ...v1.candidates[0],
          draft: {
            ...v1.candidates[0].draft,
            version: 2,
            fields: v1.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_VAL' } : f,
            ),
          },
        },
      ],
    }

    const oldWrite = createDeferred<never>()
    serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => oldWrite.promise)
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

    const { result, unmount } = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(v1) },
    )

    // Queue older edit 'OLD_VAL' and start flushing it (in flight).
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_VAL' })
    })
    let flushPromise: Promise<boolean>
    act(() => {
      flushPromise = result.current.autosave.flush()
    })
    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    })

    // While oldWrite is in flight, curator types 'LATEST_VAL' and an external v2 arrives,
    // immediately isolating 'LATEST_VAL' into conflictedDraftsRef.
    act(() => {
      result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LATEST_VAL' })
    })
    act(() => {
      result.current.context.setWorkspace(v2)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.localValue).toBe('LATEST_VAL')

    // Now the older in-flight write resolves with 409 -> MUST preserve 'LATEST_VAL', never revert to 'OLD_VAL'!
    await act(async () => {
      oldWrite.reject({ status: 409 })
      expect(await flushPromise!).toBe(false)
    })
    expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'LATEST_VAL',
      serverValue: 'REMOTE_VAL',
      needsRefresh: false,
    })
    unmount()
  })

  it('preserves trailing unsent sibling envelope patches when GET fails after a rejected 422 patch', async () => {
    const base = withNotesField(buildEnvelopeWorkspace({}))
    const rev1: CurationWorkspace = {
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: 1 },
          draft: { ...base.candidates[0].draft, version: 1 },
        },
      ],
    }

    serviceMocks.patchCurationEnvelopeField
      .mockRejectedValueOnce(Object.assign(new Error('invalid gene'), { status: 422 }))
      .mockResolvedValueOnce(
        buildEnvelopePatchResponse({
          workspace: rev1,
          value: 'SAVED_NOTE',
          before: 'Initial note',
          previousRevision: 1,
          envelopeRevision: 2,
          fieldPath: 'notes',
        }),
      )
    serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('get failed'))

    const { result, unmount } = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(rev1),
    })

    act(() => {
      result.current.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'BAD_GENE' },
        { field_key: 'notes', value: 'SAVED_NOTE' },
      ])
    })

    // First flush: gene_symbol returns 422 AND refresh GET fails -> trailing 'notes' MUST stay queued!
    await act(async () => {
      expect(await result.current.flush()).toBe(false)
    })
    expect(result.current.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(true)
    expect(result.current.isFieldPendingOrConflicted('candidate-1', 'notes')).toBe(true)

    // Next flush sends 'notes' cleanly!
    await act(async () => {
      expect(await result.current.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
    expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
      field_path: 'notes',
      value: 'SAVED_NOTE',
    })
    unmount()
  })

  it('never lets a superseded mount resend a discarded conflict when its old refresh finishes (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      // v2 changed ONLY notes (so gene_symbol would look non-overlapping to Mount 1!).
      const v2 = makeWs(2, 'BRCA1', 'Remote note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const mount1Get = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockImplementationOnce(() => mount1Get.promise)
        .mockResolvedValueOnce(v2)

      const mount1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mount1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARD_ME' })
      })
      let mount1Flush: Promise<boolean>
      act(() => {
        mount1Flush = mount1.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })

      // Unmount Mount 1 while its conflict-refresh GET is still in flight, then mount Mount 2.
      mount1.unmount()
      const mount2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(v1)) },
      )
      expect(mount2.result.current.autosave.hasConflictsNow()).toBe(true)

      // Curator clicks Discard my edit on Mount 2 (succeeds using v2).
      await act(async () => {
        expect(await mount2.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
      })
      expect(mount2.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mount2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')

      // Now Mount 1's stale GET resolves with v2 (non-overlapping notes change).
      // Mount 1 MUST NOT auto-resend the discarded edit!
      await act(async () => {
        mount1Get.resolve(v2)
        await mount1Flush!
      })

      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }
      expect(mount2.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mount2.result.current.autosave.hasPendingEdits).toBe(false)
      mount2.unmount()
    }
  })

  it('delivers late 409 conflicts from an unmounted mount live to the remounted hook (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })

      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'REMOTE_VAL')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const writeDeferred = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => writeDeferred.promise)
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => writeDeferred.promise)
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      const mount1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mount1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
      })
      let mount1Flush: Promise<boolean>
      act(() => {
        mount1Flush = mount1.result.current.flush()
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
        }
      })

      // Unmount Mount 1 and remount Mount 2 BEFORE the 409 arrives.
      mount1.unmount()
      const mount2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      expect(mount2.result.current.hasConflictsNow()).toBe(false)

      // Now Mount 1's write fails with 409 and refreshes v2 -> Mount 2 MUST receive the live conflict!
      await act(async () => {
        writeDeferred.reject({ status: 409 })
        await mount1Flush!
      })

      expect(mount2.result.current.hasConflictsNow()).toBe(true)
      expect(mount2.result.current.hasPendingEdits).toBe(true)
      expect(mount2.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_VAL',
        serverValue: 'REMOTE_VAL',
        needsRefresh: false,
      })
      await act(async () => {
        expect(await mount2.result.current.flush()).toBe(false)
      })
      mount2.unmount()
    }
  })

  it('flushes a sibling candidate recovered from conflict during another candidate flush (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const cand1 = base.candidates[0]
      const cand2 = {
        ...cand1,
        candidate_id: 'candidate-2',
        ...(isEnvelope
          ? { projection_ref: { ...cand1.projection_ref!, object_id: 'object-2', envelope_revision: 1 } }
          : {}),
        draft: {
          ...cand1.draft,
          draft_id: 'draft-2',
          candidate_id: 'candidate-2',
          version: 1,
          fields: cand1.draft.fields.map((f) => ({ ...f })),
        },
      }
      const v1: CurationWorkspace = {
        ...base,
        candidates: [
          {
            ...cand1,
            ...(isEnvelope ? { projection_ref: { ...cand1.projection_ref!, envelope_revision: 1 } } : {}),
            draft: { ...cand1.draft, version: 1 },
          },
          cand2,
        ],
      }
      // v2: both candidates advanced to version/revision 2, with ONLY notes changed on both
      // (so gene_symbol edits on BOTH candidates are non-overlapping!).
      const v2: CurationWorkspace = {
        ...v1,
        candidates: v1.candidates.map((c) => ({
          ...c,
          ...(isEnvelope ? { projection_ref: { ...c.projection_ref!, envelope_revision: 2 } } : {}),
          draft: {
            ...c.draft,
            version: 2,
            fields: c.draft.fields.map((f) =>
              f.field_key === 'notes' ? { ...f, value: 'REMOTE_NOTE' } : f,
            ),
          },
        })),
      }

      if (isEnvelope) {
        const cand2SavedResponse = {
          ...buildEnvelopePatchResponse({
            workspace: v2,
            value: 'LOCAL_2',
            before: 'BRCA1',
            previousRevision: 2,
            envelopeRevision: 3,
          }),
          object_id: 'object-2',
          projection_ref: {
            ...v2.candidates[1].projection_ref!,
            envelope_revision: 3,
          },
          candidates: [
            {
              ...v2.candidates[1],
              projection_ref: {
                ...v2.candidates[1].projection_ref!,
                envelope_revision: 3,
              },
              draft: {
                ...v2.candidates[1].draft,
                version: 3,
                fields: v2.candidates[1].draft.fields.map((f) =>
                  f.field_key === 'gene_symbol' ? { ...f, value: 'LOCAL_2' } : f,
                ),
              },
            },
          ],
        }
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 }) // cand1 409 (refresh fails)
          .mockRejectedValueOnce({ status: 409 }) // cand2 409 (refresh succeeds -> recovers cand1 & cand2!)
          .mockResolvedValueOnce(cand2SavedResponse)
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'LOCAL_1',
              before: 'BRCA1',
              previousRevision: 3,
              envelopeRevision: 4,
            }),
          )
      } else {
        const savedCand2 = {
          ...v2.candidates[1],
          draft: { ...v2.candidates[1].draft, version: 3 },
        }
        const savedCand1 = {
          ...v2.candidates[0],
          draft: { ...v2.candidates[0].draft, version: 3 },
        }
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 }) // cand1 409 (refresh fails)
          .mockRejectedValueOnce({ status: 409 }) // cand2 409 (refresh succeeds -> recovers cand1 & cand2!)
          .mockResolvedValueOnce({ candidate: savedCand2, draft: savedCand2.draft, action_log_entry: null })
          .mockResolvedValueOnce({ candidate: savedCand1, draft: savedCand1.draft, action_log_entry: null })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(v2)

      const { result, unmount } = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(v1) },
      )

      // Step 1: cand1 hits 409 and refresh fails -> cand1 is held with needsRefresh=true.
      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_1' })
      })
      await act(async () => {
        expect(await result.current.autosave.flush()).toBe(false)
      })
      expect(result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      // Step 2: switch to cand2, edit gene_symbol, and flush -> cand2's 409 refresh recovers BOTH cand2 AND cand1!
      act(() => {
        result.current.context.setActiveCandidate('candidate-2')
      })
      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_2' })
      })
      await act(async () => {
        expect(await result.current.autosave.flush()).toBe(true)
      })

      // BOTH cand2 AND recovered cand1 MUST have been flushed (4 calls total, zero pending left)!
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(4)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(4)
      }
      expect(result.current.autosave.hasPendingEdits).toBe(false)
      expect(result.current.autosave.hasConflictsNow()).toBe(false)
      unmount()
    }
  })

  it('preserves a newer same-field edit queued while Keep or needs-refresh Discard is in flight (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      // Part A: Keep succeeds while a newer local edit is typed -> newer edit moves to pending (not deleted).
      vi.clearAllMocks()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'REMOTE_VAL')
      const v3 = makeWs(3, 'KEEP_V1')
      const v4 = makeWs(4, 'TYPED_DURING_KEEP')

      const keepWrite = createDeferred<unknown>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockImplementationOnce(() => keepWrite.promise)
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v3,
              value: 'TYPED_DURING_KEEP',
              before: 'KEEP_V1',
              previousRevision: 3,
              envelopeRevision: 4,
            }),
          )
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockImplementationOnce(() => keepWrite.promise)
          .mockResolvedValueOnce({
            candidate: v4.candidates[0],
            draft: v4.candidates[0].draft,
            action_log_entry: null,
          })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      const keepHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(v1),
      })
      act(() => {
        keepHook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'KEEP_V1' })
      })
      await act(async () => {
        expect(await keepHook.result.current.flush()).toBe(false)
      })
      let keepPromise: Promise<boolean>
      act(() => {
        keepPromise = keepHook.result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
        }
      })
      // Type a newer edit on the SAME field while Keep is in flight!
      act(() => {
        keepHook.result.current.queueFieldChange({
          field_key: 'gene_symbol',
          value: 'TYPED_DURING_KEEP',
        })
      })
      await act(async () => {
        if (isEnvelope) {
          keepWrite.resolve(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'KEEP_V1',
              before: 'REMOTE_VAL',
              previousRevision: 2,
              envelopeRevision: 3,
            }),
          )
        } else {
          keepWrite.resolve({
            candidate: v3.candidates[0],
            draft: v3.candidates[0].draft,
            action_log_entry: null,
          })
        }
        expect(await keepPromise!).toBe(true)
      })
      // Newer edit MUST remain pending (NOT deleted) and save cleanly on flush!
      expect(keepHook.result.current.isFieldPendingOrConflicted('candidate-1', 'gene_symbol')).toBe(true)
      await act(async () => {
        expect(await keepHook.result.current.flush()).toBe(true)
      })
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(3)
        expect(serviceMocks.patchCurationEnvelopeField.mock.calls[2]?.[0]).toMatchObject({
          value: 'TYPED_DURING_KEEP',
          expected_revision: 3,
        })
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(3)
        expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[2]?.[0]).toMatchObject({
          expected_version: 3,
          field_changes: [{ field_key: 'gene_symbol', value: 'TYPED_DURING_KEEP' }],
        })
      }
      keepHook.unmount()

      // Part B: Repeated 409 during Keep preserves newer typed value (never overwrites with older Keep value).
      vi.clearAllMocks()
      const repeatedWrite = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockImplementationOnce(() => repeatedWrite.promise)
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockImplementationOnce(() => repeatedWrite.promise)
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(v2)
        .mockResolvedValueOnce(makeWs(3, 'REMOTE_V3'))

      const repeatHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(v1),
      })
      act(() => {
        repeatHook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'KEEP_V1' })
      })
      await act(async () => {
        expect(await repeatHook.result.current.flush()).toBe(false)
      })
      let repeatKeep: Promise<boolean>
      act(() => {
        repeatKeep = repeatHook.result.current.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
        }
      })
      act(() => {
        repeatHook.result.current.queueFieldChange({
          field_key: 'gene_symbol',
          value: 'NEWER_BEFORE_409',
        })
      })
      await act(async () => {
        repeatedWrite.reject({ status: 409 })
        expect(await repeatKeep!).toBe(false)
      })
      expect(repeatHook.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'NEWER_BEFORE_409',
        serverValue: 'REMOTE_V3',
        needsRefresh: false,
      })
      repeatHook.unmount()

      // Part C: Needs-refresh Discard MUST NOT delete a newer edit typed while Discard's GET is in flight.
      vi.clearAllMocks()
      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      const discardHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(v1),
      })
      act(() => {
        discardHook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_DISCARD' })
      })
      await act(async () => {
        expect(await discardHook.result.current.flush()).toBe(false)
      })
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = discardHook.result.current.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      act(() => {
        discardHook.result.current.queueFieldChange({
          field_key: 'gene_symbol',
          value: 'TYPED_DURING_DISCARD',
        })
      })
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })
      expect(discardHook.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'TYPED_DURING_DISCARD',
        serverValue: 'REMOTE_VAL',
        needsRefresh: false,
      })
      discardHook.unmount()
    }
  })

  it('never lets a predecessor late 409 overwrite a newer queued or saved edit on a remounted hook (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      // v2 changed ONLY notes -> Mount A's OLD would look non-overlapping!
      const v2 = makeWs(2, 'BRCA1', 'Remote note')
      const v3New = makeWs(3, 'NEW_VAL', 'Remote note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const oldWrite = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockImplementationOnce(() => oldWrite.promise)
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'NEW_VAL',
              before: 'BRCA1',
              previousRevision: 2,
              envelopeRevision: 3,
            }),
          )
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockImplementationOnce(() => oldWrite.promise)
          .mockResolvedValueOnce({
            candidate: v3New.candidates[0],
            draft: v3New.candidates[0].draft,
            action_log_entry: null,
          })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      // Mount A sends OLD against v1 and unmounts while in flight.
      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_VAL' })
      })
      let mountAFlush: Promise<boolean>
      act(() => {
        mountAFlush = mountA.result.current.flush()
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
        }
      })
      mountA.unmount()

      // Mount B opens v2 and queues NEW_VAL on the SAME field.
      const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v2)),
      })
      act(() => {
        mountB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'NEW_VAL' })
      })

      // Mount A's delayed 409 + refresh arrive -> MUST NOT replace NEW_VAL with OLD_VAL!
      await act(async () => {
        oldWrite.reject({ status: 409 })
        await mountAFlush!
      })

      await act(async () => {
        expect(await mountB.result.current.flush()).toBe(true)
      })
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
        expect(serviceMocks.patchCurationEnvelopeField.mock.calls[1]?.[0]).toMatchObject({
          value: 'NEW_VAL',
          expected_revision: 2,
        })
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
        expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0].field_changes).toEqual([
          { field_key: 'gene_symbol', value: 'NEW_VAL' },
        ])
      }
      mountB.unmount()
    }
  })

  it('propagates a completed Discard or Keep from an unmounted mount to the remounted session owner (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'BRCA1', 'Remote note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      // Mount A hits 409 + failed GET -> needsRefresh=true, then starts Discard.
      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARDED_VAL' })
      })
      await act(async () => {
        expect(await mountA.result.current.flush()).toBe(false)
      })
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = mountA.result.current.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })

      // Mount A unmounts and Mount B mounts BEFORE Discard's GET finishes.
      mountA.unmount()
      const mountB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(v1)) },
      )
      expect(mountB.result.current.autosave.hasConflictsNow()).toBe(true)

      // Mount A's Discard completes -> MUST clear Mount B's conflict immediately!
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })
      expect(mountB.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mountB.result.current.autosave.hasPendingEdits).toBe(false)

      // Subsequent external workspace v2 refresh MUST NOT resend DISCARDED_VAL!
      act(() => {
        mountB.result.current.context.setWorkspace(structuredClone(v2))
      })
      await act(async () => {
        expect(await mountB.result.current.autosave.flush()).toBe(true)
      })
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }
      mountB.unmount()
    }
  })

  it('bounds automatic debounce recovery across multiple failing candidates without ping-pong retries (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const cand1 = base.candidates[0]
      const cand2 = {
        ...cand1,
        candidate_id: 'candidate-2',
        ...(isEnvelope
          ? { projection_ref: { ...cand1.projection_ref!, object_id: 'object-2', envelope_revision: 1 } }
          : {}),
        draft: {
          ...cand1.draft,
          draft_id: 'draft-2',
          candidate_id: 'candidate-2',
          version: 1,
          fields: cand1.draft.fields.map((f) => ({ ...f })),
        },
      }
      const v1: CurationWorkspace = {
        ...base,
        candidates: [
          {
            ...cand1,
            ...(isEnvelope ? { projection_ref: { ...cand1.projection_ref!, envelope_revision: 1 } } : {}),
            draft: { ...cand1.draft, version: 1 },
          },
          cand2,
        ],
      }
      const v2: CurationWorkspace = {
        ...v1,
        candidates: v1.candidates.map((c) => ({
          ...c,
          ...(isEnvelope ? { projection_ref: { ...c.projection_ref!, envelope_revision: 2 } } : {}),
          draft: {
            ...c.draft,
            version: 2,
            fields: c.draft.fields.map((f) =>
              f.field_key === 'notes' ? { ...f, value: 'REMOTE_NOTE' } : f,
            ),
          },
        })),
      }

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValue(new Error('network down'))
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValue(new Error('network down'))
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValue(new Error('offline'))

      const { result, unmount } = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 20 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(v1) },
      )

      // Put both cand1 and cand2 into needsRefresh=true.
      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_1' })
      })
      await act(async () => {
        await result.current.autosave.flush()
      })
      act(() => {
        result.current.context.setActiveCandidate('candidate-2')
      })
      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_2' })
      })
      await act(async () => {
        await result.current.autosave.flush()
      })

      // External workspace v2 recovers BOTH cand1 and cand2; network is down so both fail.
      act(() => {
        result.current.context.setWorkspace(v2)
      })
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 250))
      })

      // Bounded to 1 automatic pass per candidate (NOT unbounded ping-pong)!
      if (isEnvelope) {
        // 2 initial 409s + 1 recovery attempt per candidate = 4 total
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(4)
      } else {
        // 2 initial 409s + 2 attempts (default maxAttempts=2) per candidate = 6 total
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(6)
      }
      unmount()
    }
  })

  it('schedules automatic recovery and clears stale refresh warning when remounting with a fresh authoritative workspace (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'BRCA1', 'Remote note')
      const v3 = makeWs(3, 'RECOVERED_VAL', 'Remote note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'RECOVERED_VAL',
              before: 'BRCA1',
              previousRevision: 2,
              envelopeRevision: 3,
            }),
          )
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockResolvedValueOnce({
            candidate: v3.candidates[0],
            draft: v3.candidates[0].draft,
            action_log_entry: null,
          })
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      const mount1 = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mount1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'RECOVERED_VAL' })
      })
      await act(async () => {
        expect(await mount1.result.current.flush()).toBe(false)
      })
      expect(mount1.result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)
      mount1.unmount()

      // Remount directly with fresh v2 (unrelated notes changed) -> MUST auto-schedule recovery & clear stale warning!
      const mount2 = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createQueryWrapper(structuredClone(v2)),
      })
      await waitFor(() => {
        if (isEnvelope) {
          expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
        } else {
          expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
        }
        expect(mount2.result.current.hasPendingEdits).toBe(false)
        expect(mount2.result.current.warning).toBeNull()
      })
      mount2.unmount()
    }
  })

  it('prevents an in-flight Discard from being auto-recovered and resent after remounting with a fresh workspace (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      // v2 changed ONLY notes -> without pendingDiscardSeqs, Mount B would auto-recover & resend DISCARD!
      const v2 = makeWs(2, 'BRCA1', 'Remote note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      const mountA = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARD' })
      })
      await act(async () => {
        expect(await mountA.result.current.flush()).toBe(false)
      })
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = mountA.result.current.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })

      // Unmount Mount A while Discard GET is in flight, then open Mount B on fresh v2.
      mountA.unmount()
      const mountB = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createQueryWrapper(structuredClone(v2)),
      })

      // Wait past debounce: Mount B MUST NOT auto-recover or resend DISCARD!
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 100))
      })
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }

      // Now Mount A's Discard completes -> clears Mount B cleanly with ZERO resends.
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })
      expect(mountB.result.current.hasConflictsNow()).toBe(false)
      expect(mountB.result.current.hasPendingEdits).toBe(false)
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }
      mountB.unmount()
    }
  })

  it('ignores obsolete predecessor GETs without advancing draftVersionsRef ahead of displayed values', async () => {
    const queryClient = new QueryClient()
    const base = withNotesField(buildWorkspace())
    const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          draft: {
            ...base.candidates[0].draft,
            version,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs(1, 'BRCA1', 'Initial note')
    const v2 = makeWs(2, 'REMOTE_A', 'Initial note')
    const v3 = makeWs(3, 'REMOTE_A', 'REMOTE_B')

    const createQueryWrapper = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={queryClient}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }

    const oldGet = createDeferred<CurationWorkspace>()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockRejectedValueOnce({ status: 409 })
    serviceMocks.fetchCurationWorkspace
      .mockImplementationOnce(() => oldGet.promise)
      .mockResolvedValueOnce(v2)
      .mockResolvedValueOnce(v3)

    const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v1)),
    })
    act(() => {
      mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
    })
    let mountAFlush: Promise<boolean>
    act(() => {
      mountAFlush = mountA.result.current.flush()
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    })
    mountA.unmount()

    // Mount B discards field A against v2 -> Mount B now has NO conflicts and displays v2 (notes='Initial note').
    const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v1)),
    })
    await act(async () => {
      expect(await mountB.result.current.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })

    // Mount A's delayed GET resolves with v3 (notes='REMOTE_B') -> ignored because Mount B has no unsaved work.
    await act(async () => {
      oldGet.resolve(v3)
      await mountAFlush!
    })

    // Editing notes on Mount B MUST still send expected_version=2 (NOT v3!) so server rejects with 409!
    act(() => {
      mountB.result.current.queueFieldChange({ field_key: 'notes', value: 'LOCAL_B' })
    })
    await act(async () => {
      expect(await mountB.result.current.flush()).toBe(false)
    })
    expect(serviceMocks.autosaveCurationCandidateDraft.mock.calls[1]?.[0]).toMatchObject({
      expected_version: 2,
      field_changes: [{ field_key: 'notes', value: 'LOCAL_B' }],
    })
    mountB.unmount()
  })

  it('reconciles stale pending sibling draft edits against Keep response instead of advancing their version unchecked', async () => {
    const base = withNotesField(buildWorkspace())
    const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          draft: {
            ...base.candidates[0].draft,
            version,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs(1, 'BRCA1', 'Initial note')
    const v2 = makeWs(2, 'REMOTE_A', 'REMOTE_B')
    const v3KeepA = makeWs(3, 'LOCAL_A', 'REMOTE_B')

    // Part A: Remounting on cached v1 after unmounted v2 refresh displays REMOTE_B immediately.
    vi.resetAllMocks()
    const queryClient = new QueryClient()
    const createQueryWrapper = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={queryClient}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const refreshDeferred = createDeferred<CurationWorkspace>()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce({
        candidate: v3KeepA.candidates[0],
        draft: v3KeepA.candidates[0].draft,
        action_log_entry: null,
      })
    serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => refreshDeferred.promise)

    const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v1)),
    })
    act(() => {
      m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
    })
    let m1Flush: Promise<boolean>
    act(() => {
      m1Flush = m1.result.current.flush()
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    })
    m1.unmount()
    await act(async () => {
      refreshDeferred.resolve(v2)
      await m1Flush!
    })

    const m2 = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createQueryWrapper(structuredClone(v1)) },
    )
    expect(m2.result.current.context.activeCandidate?.draft.fields[1].value).toBe('REMOTE_B')
    await act(async () => {
      expect(await m2.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })
    expect(m2.result.current.autosave.hasConflictsNow()).toBe(false)
    m2.unmount()

    // Part B: Direct stale pending sibling B (queued offline at v1) MUST be isolated as a conflict
    // when confirming A returns v3 with REMOTE_B (never silently advanced to v3!).
    vi.resetAllMocks()
    serviceMocks.autosaveCurationCandidateDraft
      .mockRejectedValueOnce({ status: 409 }) // A at v1 -> 409
      .mockRejectedValueOnce(new Error('offline')) // B at v1 -> offline attempt 1
      .mockRejectedValueOnce(new Error('offline')) // B at v1 -> offline attempt 2
      .mockResolvedValueOnce({
        candidate: v3KeepA.candidates[0],
        draft: v3KeepA.candidates[0].draft,
        action_log_entry: null,
      })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

    // Remount on cached v1 after v2 refresh via shared QueryClient hub keeps A's conflict
    // at v2 while B is still shown at v1 ('Initial note').
    const sharedQueryClientB = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const first = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapper(v1, sharedQueryClientB) },
    )
    act(() => {
      first.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
    })
    const cachedRef = first.result.current.context.workspace
    await act(async () => {
      expect(await first.result.current.autosave.flush()).toBe(false)
    })
    // Simulate stale B queued at v1 (e.g., cached workspace still at v1) failing offline, then Keep A at v2 -> v3.
    const staleHook = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(cachedRef, sharedQueryClientB),
    })
    first.unmount()

    act(() => {
      staleHook.result.current.queueFieldChange({ field_key: 'notes', value: 'LOCAL_B' })
    })
    await act(async () => {
      expect(await staleHook.result.current.flush()).toBe(false)
    })
    await act(async () => {
      expect(await staleHook.result.current.confirmFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
    })

    // Confirming A MUST have isolated stale pending B against REMOTE_B instead of advancing B to v3!
    expect(staleHook.result.current.getFieldConflict('candidate-1', 'notes')).toMatchObject({
      localValue: 'LOCAL_B',
      serverValue: 'REMOTE_B',
      needsRefresh: false,
    })
    await act(async () => {
      expect(await staleHook.result.current.flush()).toBe(false)
    })
    // Only 4 calls total (A 409, B offline x2, A Keep) — B was NEVER overwritten at v3!
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(4)
    staleHook.unmount()
  })

  it('replays Discard completed while unmounted onto cached remount and rejects regressing older Discards (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      // Part A: Discard completes while NO editor is mounted -> next mount on cached workspace sees server value!
      vi.clearAllMocks()
      const queryClient = new QueryClient()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'REMOTE_V2')
      const v3 = makeWs(3, 'REMOTE_V3')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      let cachedWithOptimistic: CurationWorkspace = structuredClone(v1)
      const mountA = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(v1)) },
      )
      act(() => {
        mountA.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARDED_LOCAL' })
      })
      await act(async () => {
        expect(await mountA.result.current.autosave.flush()).toBe(false)
      })
      cachedWithOptimistic = structuredClone(mountA.result.current.context.workspace)
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = mountA.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })

      // Unmount BEFORE Discard GET resolves, then resolve while NO editor is mounted!
      mountA.unmount()
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })

      // Remount with the stale cached workspace (which still held 'DISCARDED_LOCAL') -> MUST show 'REMOTE_V2'!
      const mountB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(cachedWithOptimistic)) },
      )
      expect(mountB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V2')
      expect(mountB.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mountB.result.current.autosave.hasPendingEdits).toBe(false)
      mountB.unmount()

      // Part B: Older completed Discard (v2) MUST NOT regress a newer authoritative workspace (v3)!
      vi.clearAllMocks()
      const qc2 = new QueryClient()
      const createQueryWrapper2 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc2}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const slowOldDiscardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => slowOldDiscardGet.promise)
        .mockResolvedValueOnce(v3)

      const oldMount = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper2(structuredClone(v1)),
      })
      act(() => {
        oldMount.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_OLD' })
      })
      await act(async () => {
        expect(await oldMount.result.current.flush()).toBe(false)
      })
      let oldDiscardPromise: Promise<boolean>
      act(() => {
        oldDiscardPromise = oldMount.result.current.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      oldMount.unmount()

      const newMount = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper2(structuredClone(v1)) },
      )
      // New mount completes Discard against v3 first!
      await act(async () => {
        expect(await newMount.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
      })
      expect(newMount.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V3')

      // Now old mount's delayed Discard GET returns v2 -> MUST NOT regress displayed v3 back to v2!
      await act(async () => {
        slowOldDiscardGet.resolve(v2)
        expect(await oldDiscardPromise!).toBe(true)
      })
      expect(newMount.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V3')
      expect(newMount.result.current.context.activeCandidate?.draft.version).toBe(3)
      newMount.unmount()
    }
  })

  it('restores v3 server value when a stale predecessor Discard (v2) arrives on an active v3 mount (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const queryClient = new QueryClient()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'REMOTE_V2')
      const v3 = makeWs(3, 'REMOTE_V3')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARD' })
      })
      await act(async () => {
        expect(await mountA.result.current.flush()).toBe(false)
      })
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = mountA.result.current.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      mountA.unmount()

      // Mount B opens cached v1 (hydrates conflict with 'DISCARD'), then receives external v3.
      const mountB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(v1)) },
      )
      act(() => {
        mountB.result.current.context.setWorkspace(structuredClone(v3))
      })
      expect(mountB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('DISCARD')
      expect(mountB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'REMOTE_V3',
        needsRefresh: false,
      })

      // Mount A's stale Discard GET resolves with v2 -> MUST stay at v3 AND restore 'REMOTE_V3' (NOT 'DISCARD')!
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })
      expect(mountB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V3')
      expect(mountB.result.current.context.activeCandidate?.draft.version).toBe(3)
      expect(mountB.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mountB.result.current.autosave.hasPendingEdits).toBe(false)
      mountB.unmount()
    }
  })

  it('preserves unmounted 409 non-overlapping recovery results on remount whether retry succeeds or fails (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'BRCA1', 'REMOTE_NOTE')
      const v3 = makeWs(3, 'LOCAL_GENE', 'REMOTE_NOTE')

      // Part A: Unmounted recovery retry SUCCEEDS -> remount on cached v1 displays v3 with 'LOCAL_GENE' saved!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const createWrapperA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const getDeferredA = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockResolvedValueOnce(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'LOCAL_GENE',
              before: 'BRCA1',
              previousRevision: 2,
              envelopeRevision: 3,
            }),
          )
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockResolvedValueOnce({
            candidate: v3.candidates[0],
            draft: v3.candidates[0].draft,
            action_log_entry: null,
          })
      }
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => getDeferredA.promise)

      const m1A = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      act(() => {
        m1A.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = m1A.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      m1A.unmount()
      await act(async () => {
        getDeferredA.resolve(v2)
        expect(await flushA!).toBe(true)
      })

      const m2A = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperA(structuredClone(v1)) },
      )
      expect(m2A.result.current.context.activeCandidate?.draft.fields[0].value).toBe('LOCAL_GENE')
      expect(m2A.result.current.context.activeCandidate?.draft.fields[1].value).toBe('REMOTE_NOTE')
      expect(m2A.result.current.context.activeCandidate?.draft.version).toBe(3)
      expect(m2A.result.current.autosave.hasPendingEdits).toBe(false)
      expect(m2A.result.current.autosave.warning).toBeNull()
      m2A.unmount()

      // Part B: Unmounted recovery retry FAILS (network error) -> remount preserves edit, warning, and retries cleanly!
      vi.resetAllMocks()
      const qcB = new QueryClient()
      const createWrapperB = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcB}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const getDeferredB = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValue(new Error('network down'))
      } else {
        serviceMocks.autosaveCurationCandidateDraft
          .mockRejectedValueOnce({ status: 409 })
          .mockRejectedValue(new Error('network down'))
      }
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => getDeferredB.promise)

      const m1B = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperB(structuredClone(v1)),
      })
      act(() => {
        m1B.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_GENE' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = m1B.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      m1B.unmount()
      await act(async () => {
        getDeferredB.resolve(v2)
        expect(await flushB!).toBe(false)
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })

      const m2B = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperB(structuredClone(v1)) },
      )
      expect(m2B.result.current.context.activeCandidate?.draft.fields[0].value).toBe('LOCAL_GENE')
      expect(m2B.result.current.context.activeCandidate?.draft.fields[1].value).toBe('REMOTE_NOTE')
      expect(m2B.result.current.autosave.hasPendingEdits).toBe(true)
      expect(m2B.result.current.autosave.warning).toContain('could not')

      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockResolvedValueOnce(
          buildEnvelopePatchResponse({
            workspace: v2,
            value: 'LOCAL_GENE',
            before: 'BRCA1',
            previousRevision: 2,
            envelopeRevision: 3,
          }),
        )
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce({
          candidate: v3.candidates[0],
          draft: v3.candidates[0].draft,
          action_log_entry: null,
        })
      }

      await act(async () => {
        expect(await m2B.result.current.autosave.flush()).toBe(true)
      })
      expect(m2B.result.current.autosave.hasPendingEdits).toBe(false)
      expect(m2B.result.current.autosave.warning).toBeNull()
      expect(m2B.result.current.context.activeCandidate?.draft.fields[0].value).toBe('LOCAL_GENE')
      m2B.unmount()
    }
  })

  it('prevents an active needsRefresh Discard GET (v2) from regressing an external v3 workspace (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'REMOTE_V2')
      const v3 = makeWs(3, 'REMOTE_V3')

      const discardGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => discardGet.promise)

      const { result, unmount } = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1)) },
      )
      act(() => {
        result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'DISCARD' })
      })
      await act(async () => {
        expect(await result.current.autosave.flush()).toBe(false)
      })
      let discardPromise: Promise<boolean>
      act(() => {
        discardPromise = result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })

      // External v3 arrives while active Discard GET is in flight.
      act(() => {
        result.current.context.setWorkspace(structuredClone(v3))
      })

      // Discard GET resolves with stale v2 -> MUST stay at v3 and display 'REMOTE_V3'!
      await act(async () => {
        discardGet.resolve(v2)
        expect(await discardPromise!).toBe(true)
      })
      expect(result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V3')
      expect(result.current.context.activeCandidate?.draft.version).toBe(3)
      expect(result.current.autosave.hasConflictsNow()).toBe(false)
      expect(result.current.autosave.hasPendingEdits).toBe(false)
      unmount()
    }
  })

  it('buffers superseded 409 refreshes across unmount gaps and buffers unmounted Retry refresh with fresh warning (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'REMOTE_V2', 'REMOTE_NOTE')

      // Part A: Superseded Mount A's 409 refresh finishes after Mount B opened & closed -> buffered for Mount C!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const createWrapperA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const getA = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => getA.promise)

      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mountA.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      mountA.unmount()

      // Mount B opens (superseding Mount A) and closes BEFORE Mount A's GET finishes.
      const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)
      mountB.unmount()

      await act(async () => {
        getA.resolve(v2)
        await flushA!
      })

      // Mount C opens on cached v1 -> MUST receive buffered v2 and transition conflict to needsRefresh=false!
      const mountC = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperA(structuredClone(v1)) },
      )
      expect(mountC.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_A',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })
      expect(mountC.result.current.context.activeCandidate?.draft.fields[1].value).toBe('REMOTE_NOTE')
      mountC.unmount()

      // Part B: Explicit Retry refresh succeeds while unmounted -> buffers v2 and clears stale refresh-failed warning!
      vi.resetAllMocks()
      const qcB = new QueryClient()
      const createWrapperB = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcB}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const retryGet = createDeferred<CurationWorkspace>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => retryGet.promise)

      const retryMount1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperB(structuredClone(v1)),
      })
      act(() => {
        retryMount1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_RETRY' })
      })
      await act(async () => {
        expect(await retryMount1.result.current.flush()).toBe(false)
      })
      expect(retryMount1.result.current.warning).toBe(
        isEnvelope ? ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING : DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
      )
      let retryPromise: Promise<boolean>
      act(() => {
        retryPromise = retryMount1.result.current.refreshFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      retryMount1.unmount()

      await act(async () => {
        retryGet.resolve(v2)
        await retryPromise!
      })

      const retryMount2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperB(structuredClone(v1)) },
      )
      expect(retryMount2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_RETRY',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })
      expect(retryMount2.result.current.context.activeCandidate?.draft.fields[1].value).toBe('REMOTE_NOTE')
      expect(retryMount2.result.current.autosave.warning).toBe(CONFLICT_DECISION_REQUIRED_WARNING)
      retryMount2.unmount()
    }
  })

  it('reconciles a failed predecessor edit against the receiving owner untouched v3/v4 snapshot instead of inheriting a sibling precondition or treating optimistic values as serverValue (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'BRCA1', 'Remote note v2')
      const v3 = makeWs(3, 'REMOTE_A', 'Remote note v2')
      const v4 = makeWs(4, 'REMOTE_A', 'NEW_B')

      // Part A (Finding #1): Mount B has pending sibling NEW_B at v3; Mount A's failed OLD_A (from v2)
      // MUST be isolated against REMOTE_A instead of inheriting expected_version/revision=3!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const createWrapperA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const oldRetryA = createDeferred<never>()
      let mountADraftCalls = 0
      let mountBDraftCalls = 0
      let mountBOnline = false
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          if (req.field_path === 'fields.gene_symbol' || req.value === 'OLD_A') {
            mountADraftCalls += 1
            if (mountADraftCalls === 1) {
              throw { status: 409 }
            }
            return oldRetryA.promise
          }
          mountBDraftCalls += 1
          if (mountBDraftCalls === 1) {
            throw { status: 409 }
          }
          if (!mountBOnline) {
            throw new Error('offline')
          }
          return buildEnvelopePatchResponse({
            workspace: v3,
            value: 'NEW_B',
            before: 'Remote note v2',
            previousRevision: 3,
            envelopeRevision: 4,
            fieldPath: 'fields.notes',
            fieldKey: 'notes',
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
          const isOldA = req.field_changes.some(
            (c: { field_key: string }) => c.field_key === 'gene_symbol',
          )
          if (isOldA && req.expected_version !== 3) {
            mountADraftCalls += 1
            if (mountADraftCalls === 1) {
              throw { status: 409 }
            }
            if (mountADraftCalls === 2) {
              return oldRetryA.promise
            }
            throw new Error('offline')
          }
          mountBDraftCalls += 1
          if (mountBDraftCalls === 1) {
            throw { status: 409 }
          }
          if (!mountBOnline) {
            throw new Error('offline')
          }
          return {
            candidate: v4.candidates[0],
            draft: v4.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(v2) // Mount A 409 refresh
        .mockResolvedValueOnce(v3) // Mount B 409 refresh

      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_A' })
      })
      let mountAFlush: Promise<boolean>
      act(() => {
        mountAFlush = mountA.result.current.flush()
      })
      await waitFor(() => {
        expect(mountADraftCalls).toBe(2)
      })
      mountA.unmount()

      const mountB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperA(structuredClone(v2)) },
      )
      act(() => {
        mountB.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NEW_B' })
      })
      await act(async () => {
        expect(await mountB.result.current.autosave.flush()).toBe(false)
      })
      expect(mountB.result.current.autosave.hasPendingEdits).toBe(true)

      // Mount A's v2 retry fails offline -> MUST isolate OLD_A against REMOTE_A (NOT merge into NEW_B at v3!)
      await act(async () => {
        oldRetryA.reject(new Error('offline'))
        await mountAFlush!
      })
      expect(mountB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'OLD_A',
        serverValue: 'REMOTE_A',
        needsRefresh: false,
      })

      // Flushing Mount B MUST send ONLY notes='NEW_B' (never gene_symbol='OLD_A') and return false!
      mountBOnline = true
      await act(async () => {
        expect(await mountB.result.current.autosave.flush()).toBe(false)
      })
      if (isEnvelope) {
        const lastCall = serviceMocks.patchCurationEnvelopeField.mock.calls.at(-1)?.[0]
        expect(lastCall).toMatchObject({ expected_revision: 3, value: 'NEW_B' })
      } else {
        const lastCall = serviceMocks.autosaveCurationCandidateDraft.mock.calls.at(-1)?.[0]
        expect(lastCall).toMatchObject({
          expected_version: 3,
          field_changes: [{ field_key: 'notes', value: 'NEW_B' }],
        })
      }
      mountB.unmount()

      // Part B (Finding #2): Mount B is clean at v4 (REMOTE_A, NEW_B) after an unrelated save;
      // Mount A's failed OLD_A (from v2) MUST record serverValue='REMOTE_A' (never 'OLD_A'),
      // and Discard MUST restore 'REMOTE_A' even under fresh-object workspace updates!
      vi.resetAllMocks()
      const qcB = new QueryClient()
      const createWrapperB = (initial: CurationWorkspace) => {
        return function CloningQueryWrapper({ children }: { children: ReactNode }) {
          const [wsState, setWsState] = useState<CurationWorkspace>(initial)
          const setWorkspaceWithClone = useCallback(
            (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
              // Simulate React Query replaceEqualDeep returning a fresh reference
              // not present in selfWrittenWorkspacesRef.
              setWsState((cur) => structuredClone(typeof next === 'function' ? next(cur) : next))
            },
            [],
          )
          const value = useMemo(
            () => ({
              workspace: wsState,
              setWorkspace: setWorkspaceWithClone,
              session: wsState.session,
              candidates: wsState.candidates,
              activeCandidateId: wsState.active_candidate_id ?? wsState.candidates[0]?.candidate_id ?? null,
              activeCandidate: wsState.candidates[0] ?? null,
              setActiveCandidate: vi.fn(),
            }),
            [setWorkspaceWithClone, wsState],
          )
          return (
            <QueryClientProvider client={qcB}>
              <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
            </QueryClientProvider>
          )
        }
      }
      const oldRetryB = createDeferred<never>()
      let mA2Calls = 0
      let mB2Calls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          if (req.field_path === 'fields.gene_symbol' || req.value === 'OLD_A') {
            mA2Calls += 1
            if (mA2Calls === 1) {
              throw { status: 409 }
            }
            return oldRetryB.promise
          }
          mB2Calls += 1
          if (mB2Calls === 1) {
            throw { status: 409 }
          }
          return buildEnvelopePatchResponse({
            workspace: v3,
            value: 'NEW_B',
            before: 'Remote note v2',
            previousRevision: 3,
            envelopeRevision: 4,
            fieldPath: 'fields.notes',
            fieldKey: 'notes',
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
          const isOldA = req.field_changes.some(
            (c: { field_key: string }) => c.field_key === 'gene_symbol',
          )
          if (isOldA) {
            mA2Calls += 1
            if (mA2Calls === 1) {
              throw { status: 409 }
            }
            if (mA2Calls === 2) {
              return oldRetryB.promise
            }
            throw new Error('offline')
          }
          mB2Calls += 1
          if (mB2Calls === 1) {
            throw { status: 409 }
          }
          return {
            candidate: v4.candidates[0],
            draft: v4.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(v2)
        .mockResolvedValueOnce(v3)

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperB(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_A' })
      })
      let flushA2: Promise<boolean>
      act(() => {
        flushA2 = mA2.result.current.flush()
      })
      await waitFor(() => {
        expect(mA2Calls).toBe(2)
      })
      mA2.unmount()

      const mB2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapperB(structuredClone(v2)) },
      )
      act(() => {
        mB2.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NEW_B' })
      })
      let flushB2: Promise<boolean>
      act(() => {
        flushB2 = mB2.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(mB2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_A')
        expect(mB2.result.current.context.activeCandidate?.draft.fields[1].value).toBe('NEW_B')
      })

      await act(async () => {
        oldRetryB.reject(new Error('offline'))
        await flushA2!
        expect(await flushB2!).toBe(false)
      })
      expect(mB2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'OLD_A',
        serverValue: 'REMOTE_A',
        needsRefresh: false,
      })

      await act(async () => {
        expect(await mB2.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
      })
      expect(mB2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_A')
      expect(mB2.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mB2.result.current.autosave.hasPendingEdits).toBe(false)
      mB2.unmount()
    }
  })

  it('transfers an inherited pending edit immediately to held conflict on predecessor 409 without resending on beforeunload (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const queryClient = new QueryClient()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const unmountWrite = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => unmountWrite.promise)
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => unmountWrite.promise)
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      // Mount A queues an edit and unmounts -> persists pending edit and starts keepalive flush.
      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(base)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_INHERITED' })
      })
      mountA.unmount()

      // Mount B opens BEFORE Mount A's keepalive flush settles and hydrates the SAME pending edit.
      const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(base)),
      })
      expect(mountB.result.current.hasPendingEdits).toBe(true)

      // Mount A's keepalive flush receives 409 and its GET fails -> Mount B MUST isolate it immediately!
      await act(async () => {
        unmountWrite.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })

      expect(mountB.result.current.hasConflictsNow()).toBe(true)
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_INHERITED',
        needsRefresh: true,
      })
      expect(mountB.result.current.warning).toBe(
        isEnvelope ? ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING : DRAFT_CONFLICT_REFRESH_FAILED_WARNING,
      )

      // beforeunload MUST be prevented and MUST NOT send any duplicate PATCH!
      const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
      act(() => {
        window.dispatchEvent(beforeUnloadEvent)
      })
      expect(beforeUnloadEvent.defaultPrevented).toBe(true)
      if (isEnvelope) {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      } else {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      }
      mountB.unmount()
    }
  })

  it('never retries or requeues an already-conflicted field when an in-flight duplicate fails with a network error (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const queryClient = new QueryClient()
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const nextRev = (base.candidates[0].projection_ref?.envelope_revision ?? 1) + 1
      const v2: CurationWorkspace = {
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: nextRev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: 2,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: 'REMOTE_V2' } : f,
              ),
            },
          },
        ],
      }
      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const mountAWrite = createDeferred<never>()
      const mountBWrite = createDeferred<never>()
      let writeCount = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          writeCount += 1
          if (writeCount === 1) return mountAWrite.promise
          if (writeCount === 2) return mountBWrite.promise
          return Promise.reject(new Error('unexpected extra retry'))
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          writeCount += 1
          if (writeCount === 1) return mountAWrite.promise
          if (writeCount === 2) return mountBWrite.promise
          return Promise.reject(new Error('unexpected extra retry'))
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      // Mount A queues edit and unmounts -> starts keepalive PATCH (call #1).
      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(base)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_DUP' })
      })
      mountA.unmount()

      // Mount B hydrates the same pending edit and starts a duplicate flush (call #2).
      const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(base)),
      })
      let mountBFlush: Promise<boolean>
      act(() => {
        mountBFlush = mountB.result.current.flush()
      })
      await waitFor(() => {
        expect(writeCount).toBe(2)
      })

      // Mount A receives 409 -> Mount B immediately records conflict against REMOTE_V2.
      await act(async () => {
        mountAWrite.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_DUP',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      // Mount B's in-flight duplicate fails with a network error -> MUST NOT retry (writeCount stays 2)
      // and MUST NOT requeue gene_symbol into pending!
      await act(async () => {
        mountBWrite.reject(new Error('network down'))
        await mountBFlush!
      })
      expect(writeCount).toBe(2)
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_DUP',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      // beforeunload MUST be prevented and MUST NOT resend gene_symbol!
      const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
      act(() => {
        window.dispatchEvent(beforeUnloadEvent)
      })
      expect(beforeUnloadEvent.defaultPrevented).toBe(true)
      expect(writeCount).toBe(2)
      mountB.unmount()
    }
  })

  it('preserves per-field preconditions across persisted mixed-version queues so cached optimistic siblings never become conflicts (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: version } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'BRCA1', 'b2')
      const v3 = makeWs(3, 'REMOTE_A', 'b2')
      const v4 = makeWs(4, 'REMOTE_A', 'NEW_B')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const mountARetry = createDeferred<never>()
      let mountACalls = 0
      let mountBCalls = 0
      let mountCOnline = false
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          if (req.field_path === 'fields.gene_symbol' || req.value === 'OLD_A') {
            mountACalls += 1
            if (mountACalls === 1) throw { status: 409 }
            return mountARetry.promise
          }
          mountBCalls += 1
          if (mountBCalls === 1) throw { status: 409 }
          if (!mountCOnline) throw new Error('offline')
          return buildEnvelopePatchResponse({
            workspace: v3,
            value: 'NEW_B',
            before: 'b2',
            previousRevision: 3,
            envelopeRevision: 4,
            fieldPath: 'fields.notes',
            fieldKey: 'notes',
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
          const isOldA = req.field_changes.some(
            (c: { field_key: string }) => c.field_key === 'gene_symbol',
          )
          if (isOldA && !mountCOnline) {
            mountACalls += 1
            if (mountACalls === 1) throw { status: 409 }
            if (mountACalls === 2) return mountARetry.promise
            throw new Error('offline')
          }
          mountBCalls += 1
          if (mountBCalls === 1) throw { status: 409 }
          if (!mountCOnline) throw new Error('offline')
          return {
            candidate: v4.candidates[0],
            draft: v4.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(v2) // Mount A 409 refresh
        .mockResolvedValueOnce(v3) // Mount B 409 refresh

      // 1) Mount A has outstanding v2 recovery PATCH for gene_symbol='OLD_A', then unmounts.
      const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createQueryWrapper(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'OLD_A' })
      })
      let mountAFlush: Promise<boolean>
      act(() => {
        mountAFlush = mountA.result.current.flush()
      })
      await waitFor(() => {
        expect(mountACalls).toBe(2)
      })
      mountA.unmount()

      // 2) Mount B reaches v3 (REMOTE_A, b2), edits notes='NEW_B' offline, and unmounts preserving cached optimistic v3.
      const mountB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(v2)) },
      )
      act(() => {
        mountB.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NEW_B' })
      })
      await act(async () => {
        expect(await mountB.result.current.autosave.flush()).toBe(false)
      })
      const cachedOptimisticV3 = structuredClone(mountB.result.current.context.workspace)
      expect(cachedOptimisticV3.candidates[0].draft.version).toBe(3)
      expect(cachedOptimisticV3.candidates[0].draft.fields[0].value).toBe('REMOTE_A')
      expect(cachedOptimisticV3.candidates[0].draft.fields[1].value).toBe('NEW_B')
      mountB.unmount()

      // 3) While NO editor is mounted, Mount A's older v2 recovery PATCH fails offline!
      await act(async () => {
        mountARetry.reject(new Error('offline'))
        await mountAFlush!
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })

      // 4) Mount C reopens the cached optimistic v3 workspace ->
      //    OLD_A MUST be isolated against REMOTE_A, while NEW_B stays pending at v3 (NOT conflicted)!
      const mountC = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createQueryWrapper(structuredClone(cachedOptimisticV3)) },
      )
      expect(mountC.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'OLD_A',
        serverValue: 'REMOTE_A',
        needsRefresh: false,
      })
      expect(mountC.result.current.autosave.getFieldConflict('candidate-1', 'notes')).toBeNull()

      // 5) Flushing Mount C saves NEW_B at v3->v4 cleanly; Discarding OLD_A restores REMOTE_A!
      mountCOnline = true
      await act(async () => {
        expect(await mountC.result.current.autosave.flush()).toBe(false)
      })
      await act(async () => {
        expect(await mountC.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
      })
      expect(mountC.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_A')
      expect(mountC.result.current.context.activeCandidate?.draft.fields[1].value).toBe('NEW_B')
      expect(mountC.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(mountC.result.current.autosave.hasPendingEdits).toBe(false)
      mountC.unmount()
    }
  })

  it('keeps an isolated draft field conflicted when a filtered transport retry saves only its sibling', async () => {
    vi.resetAllMocks()
    const queryClient = new QueryClient()
    const base = withNotesField(buildWorkspace())
    const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          draft: {
            ...base.candidates[0].draft,
            version,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs(1, 'BRCA1', 'Initial note')
    const v2 = makeWs(2, 'BRCA1', 'Initial note')
    const v3 = makeWs(3, 'BRCA1', 'SIBLING_SAVED')
    const v4 = makeWs(4, 'MINE', 'SIBLING_SAVED')

    const createQueryWrapper = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={queryClient}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }

    const mountAWrite = createDeferred<never>()
    const mountBAttempt1 = createDeferred<never>()
    const calls: Array<{ keys: string[] }> = []
    serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
      calls.push({ keys: req.field_changes.map((c: { field_key: string }) => c.field_key) })
      if (calls.length === 1) return mountAWrite.promise
      if (calls.length === 2) return mountBAttempt1.promise
      if (calls.length === 3) {
        return {
          candidate: v3.candidates[0],
          draft: v3.candidates[0].draft,
          action_log_entry: null,
        }
      }
      return {
        candidate: v4.candidates[0],
        draft: v4.candidates[0].draft,
        action_log_entry: null,
      }
    })
    serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

    const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createQueryWrapper(structuredClone(v1)),
    })
    act(() => {
      mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
    })
    mountA.unmount()

    const mountB = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createQueryWrapper(structuredClone(v2)) },
    )
    act(() => {
      mountB.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'SIBLING_SAVED' })
    })
    let flushB: Promise<boolean>
    act(() => {
      flushB = mountB.result.current.autosave.flush()
    })
    await waitFor(() => {
      expect(calls).toHaveLength(2)
    })

    // Mount A gets 409 + failed GET -> Mount B isolates gene_symbol.
    await act(async () => {
      mountAWrite.reject({ status: 409 })
      await new Promise((resolve) => window.setTimeout(resolve, 20))
    })
    expect(mountB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
      localValue: 'MINE',
      needsRefresh: true,
    })

    // Mount B's attempt 1 fails with a network error -> retry sends ONLY notes (v3),
    // which verifies gene_symbol unchanged ('BRCA1') and drains recovered gene_symbol ('MINE') at v4!
    await act(async () => {
      mountBAttempt1.reject(new Error('transient'))
      expect(await flushB!).toBe(true)
    })
    expect(calls[2]?.keys).toEqual(['notes'])
    expect(calls[3]?.keys).toEqual(['gene_symbol'])
    expect(mountB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('MINE')
    expect(mountB.result.current.context.activeCandidate?.draft.fields[1].value).toBe('SIBLING_SAVED')
    expect(mountB.result.current.autosave.hasPendingEdits).toBe(false)
    mountB.unmount()
  })

  it('prevents superseded mounts from retrying or sending subsequent patches for fields isolated by the active owner (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      vi.resetAllMocks()
      const queryClient = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = base.candidates[0].projection_ref?.envelope_revision ?? 1
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev1 + (version - 1) } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')
      const v2 = makeWs(2, 'REMOTE_GENE', 'Initial note')

      const createQueryWrapper = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={queryClient}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      if (!isEnvelope) {
        // Draft: B isolates gene_symbol via 409 first, then superseded A's keepalive fails offline -> A MUST NOT send attempt 2!
        const mountAWrite = createDeferred<never>()
        let calls = 0
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls += 1
          if (calls === 1) return mountAWrite.promise
          if (calls === 2) throw { status: 409 }
          throw new Error('unexpected third call from superseded mount')
        })
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

        const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createQueryWrapper(structuredClone(v1)),
        })
        act(() => {
          mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
        })
        mountA.unmount()

        const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createQueryWrapper(structuredClone(v1)),
        })
        await act(async () => {
          expect(await mountB.result.current.flush()).toBe(false)
        })
        expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
          localValue: 'LOCAL_A',
          serverValue: 'REMOTE_GENE',
          needsRefresh: false,
        })

        await act(async () => {
          mountAWrite.reject(new Error('offline'))
          await new Promise((resolve) => window.setTimeout(resolve, 20))
        })
        expect(calls).toBe(2)
        mountB.unmount()
      } else {
        // Envelope: A queues [notes, gene_symbol], unmounts with notes in flight; B isolates gene_symbol via 409;
        // A's notes patch succeeds -> superseded A MUST NOT proceed to send gene_symbol!
        const mountANotesWrite = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
        const sentPaths: string[] = []
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          sentPaths.push(req.field_path)
          if (sentPaths.length === 1) return mountANotesWrite.promise
          throw { status: 409 }
        })
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

        const mountA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createQueryWrapper(structuredClone(v1)),
        })
        act(() => {
          mountA.result.current.queueFieldChanges([
            { field_key: 'notes', value: 'NOTE_A' },
            { field_key: 'gene_symbol', value: 'LOCAL_A' },
          ])
        })
        mountA.unmount()
        await waitFor(() => {
          expect(sentPaths).toHaveLength(1)
        })

        const mountB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createQueryWrapper(structuredClone(v1)),
        })
        await act(async () => {
          expect(await mountB.result.current.flush()).toBe(false)
        })
        expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
          localValue: 'LOCAL_A',
          serverValue: 'REMOTE_GENE',
          needsRefresh: false,
        })

        const callsBefore = sentPaths.length
        await act(async () => {
          mountANotesWrite.resolve(
            buildEnvelopePatchResponse({
              workspace: v1,
              value: 'NOTE_A',
              before: 'Initial note',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
              fieldPath: 'fields.notes',
              fieldKey: 'notes',
            }),
          )
          await new Promise((resolve) => window.setTimeout(resolve, 20))
        })
        expect(sentPaths.length).toBe(callsBefore)
        mountB.unmount()
      }
    }
  })

  it('preserves a persisted needsRefresh 409 conflict when an unmounted duplicate fails offline, drops rejected unmount envelope patches, and keeps ordinary pending warnings null (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      // Part A (Finding #3): A & B unmount with duplicate saves; A gets 409 + offline GET;
      // B fails offline -> C MUST still see the held conflict and prevent beforeunload!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const createWrapperA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const writeA = createDeferred<never>()
      const writeB = createDeferred<never>()
      let calls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          calls += 1
          if (calls === 1) return writeA.promise
          if (calls === 2) return writeB.promise
          return Promise.reject(new Error('offline'))
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          calls += 1
          if (calls === 1) return writeA.promise
          if (calls === 2) return writeB.promise
          return Promise.reject(new Error('offline'))
        })
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValue(new Error('offline'))

      const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(base)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_BOTH' })
      })
      mA.unmount()

      const mB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(base)),
      })
      // Finding #5 check right here: reopening while an ordinary save is outstanding MUST NOT show a conflict warning!
      expect(mB.result.current.warning).toBeNull()
      mB.unmount()

      await waitFor(() => {
        expect(calls).toBe(2)
      })
      await act(async () => {
        writeA.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })
      await act(async () => {
        writeB.reject(new Error('offline'))
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })

      const mC = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperA(structuredClone(base)),
      })
      expect(mC.result.current.hasConflictsNow()).toBe(true)
      expect(mC.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_BOTH',
        needsRefresh: true,
      })
      const callsBeforeUnload = calls
      const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
      act(() => {
        window.dispatchEvent(beforeUnloadEvent)
      })
      expect(beforeUnloadEvent.defaultPrevented).toBe(true)
      expect(calls).toBe(callsBeforeUnload)
      mC.unmount()

      // Part B (Finding #4): Envelope edit rejected with 422 during unmount MUST NOT be resent after remount!
      if (isEnvelope) {
        vi.resetAllMocks()
        const qcR = new QueryClient()
        const createWrapperR = (initial: CurationWorkspace) => {
          const Inner = createWrapper(initial)
          return function QueryWrapper({ children }: { children: ReactNode }) {
            return (
              <QueryClientProvider client={qcR}>
                <Inner>{children}</Inner>
              </QueryClientProvider>
            )
          }
        }
        const rejectedErr = Object.assign(new Error('Conformance rule rejected value'), {
          status: 422,
        })
        const patchDeferred = createDeferred<never>()
        serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => patchDeferred.promise)
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(base))

        const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createWrapperR(structuredClone(base)),
        })
        act(() => {
          m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
        })
        m1.unmount()

        await act(async () => {
          patchDeferred.reject(rejectedErr)
          await new Promise((resolve) => window.setTimeout(resolve, 20))
        })

        const m2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createWrapperR(structuredClone(base)),
        })
        expect(m2.result.current.hasPendingEdits).toBe(false)
        await act(async () => {
          expect(await m2.result.current.flush()).toBe(true)
        })
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
        m2.unmount()
      }
    }
  })

  it('preserves confirmation requirement against late duplicate 409 and isolates newer same-precondition edits on predecessor 409 (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
      const rev1 = base.candidates[0].projection_ref?.envelope_revision ?? 1
      const makeWs = (version: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev1 + (version - 1) } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1')
      const v2 = makeWs(2, 'COMPETING_V2')
      const v3Reverted = makeWs(3, 'BRCA1')

      // Part A (Finding #1): Late duplicate 409 from A after B established requiresConfirmation at v2
      // MUST NOT allow v3 (which reverted to BRCA1) to auto-save without curator confirmation!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const createWrapperA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const mountAWrite = createDeferred<never>()
      let callsA = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          callsA += 1
          if (callsA === 1) return mountAWrite.promise
          return Promise.reject({ status: 409 })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          callsA += 1
          if (callsA === 1) return mountAWrite.promise
          return Promise.reject({ status: 409 })
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(v2) // Mount B refresh
        .mockResolvedValueOnce(v3Reverted) // Mount A delayed refresh

      const mountA = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      act(() => {
        mountA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_MINE' })
      })
      mountA.unmount()

      const mountB = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createWrapperA(structuredClone(v1)),
      })
      await act(async () => {
        expect(await mountB.result.current.flush()).toBe(false)
      })
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_MINE',
        serverValue: 'COMPETING_V2',
        needsRefresh: false,
      })

      // Now A's delayed 409 + v3 (back to BRCA1) arrive -> MUST remain conflicted, ZERO auto-save!
      await act(async () => {
        mountAWrite.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 100))
      })
      expect(callsA).toBe(2)
      expect(mountB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_MINE',
        serverValue: 'BRCA1',
        needsRefresh: false,
      })
      mountB.unmount()

      // Part B (Finding #2): Newer local edit 'MINE2' on Mount B against the SAME stale v1 precondition
      // MUST be retained and isolated into held conflict state when A receives 409 + failed GET!
      vi.resetAllMocks()
      const qcB = new QueryClient()
      const createWrapperB = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcB}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const writeA2 = createDeferred<never>()
      let callsB = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          callsB += 1
          return writeA2.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          callsB += 1
          return writeA2.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperB(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE1' })
      })
      mA2.unmount()

      const mB2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapperB(structuredClone(v1)),
      })
      act(() => {
        mB2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE2' })
      })

      await act(async () => {
        writeA2.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })
      expect(mB2.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE2',
        needsRefresh: true,
      })
      const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
      act(() => {
        window.dispatchEvent(beforeUnloadEvent)
      })
      expect(beforeUnloadEvent.defaultPrevented).toBe(true)
      expect(callsB).toBe(1)
      mB2.unmount()
    }
  })

  it('hands off trailing envelope patches on 422 rejection across remount, schedules handed-off patches, and prunes live pending rejected patches', async () => {
    const base = withNotesField(buildEnvelopeWorkspace({}))
    const rev1 = base.candidates[0].projection_ref!.envelope_revision
    const makeWs = (revOffset: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev1 + revOffset },
          draft: {
            ...base.candidates[0].draft,
            version: 1 + revOffset,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs(0, 'BRCA1', 'Initial note')

    // Part A (Finding #3 + #4): A queues [gene_symbol, notes], starts flush, unmounts while gene_symbol is in flight;
    // B mounts; gene_symbol gets 422 + GET succeeds -> B restores gene_symbol='BRCA1' AND automatically saves notes='TRAIL_B'!
    vi.resetAllMocks()
    const qcA = new QueryClient()
    const createWrapperA = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qcA}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const rejectedErr = Object.assign(new Error('Rule rejected'), { status: 422 })
    const firstPatch = createDeferred<never>()
    const sentPaths: string[] = []
    serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
      sentPaths.push(req.field_path)
      if (sentPaths.length === 1) return firstPatch.promise
      return buildEnvelopePatchResponse({
        workspace: v1,
        value: 'TRAIL_B',
        before: 'Initial note',
        previousRevision: rev1,
        envelopeRevision: rev1 + 1,
        fieldPath: 'fields.notes',
        fieldKey: 'notes',
      })
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v1))

    const mA = renderHook(() => useAutosave({ debounceMs: 20 }), {
      wrapper: createWrapperA(structuredClone(v1)),
    })
    act(() => {
      mA.result.current.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'BAD_A' },
        { field_key: 'notes', value: 'TRAIL_B' },
      ])
    })
    let flushA: Promise<boolean>
    act(() => {
      flushA = mA.result.current.flush()
    })
    await waitFor(() => {
      expect(sentPaths).toHaveLength(1)
    })
    mA.unmount()

    const mB = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 20 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapperA(structuredClone(v1)) },
    )
    await act(async () => {
      firstPatch.reject(rejectedErr)
      await flushA!
    })
    // Trailing patch 'notes' MUST be handed off and scheduled automatically, while rejected 'gene_symbol' is restored to 'BRCA1'!
    await waitFor(() => {
      expect(sentPaths).toHaveLength(2)
      expect(mB.result.current.autosave.hasPendingEdits).toBe(false)
    })
    expect(sentPaths[1]).toBe('notes')
    expect(mB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')
    expect(mB.result.current.context.activeCandidate?.draft.fields[1].value).toBe('TRAIL_B')
    mB.unmount()

    // Part B (Finding #5): B hydrates pending gene_symbol BEFORE A's keepalive PATCH receives 422 ->
    // B drops gene_symbol from live pendingEnvelopesRef and does NOT resend it on flush()!
    vi.resetAllMocks()
    const qcB = new QueryClient()
    const createWrapperB = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qcB}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const keepalivePatch = createDeferred<never>()
    serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => keepalivePatch.promise)
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v1))

    const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapperB(structuredClone(v1)),
    })
    act(() => {
      mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422_LIVE' })
    })
    mA2.unmount()

    const mB2 = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createWrapperB(structuredClone(v1)) },
    )
    expect(mB2.result.current.autosave.hasPendingEdits).toBe(true)

    await act(async () => {
      keepalivePatch.reject(rejectedErr)
      await new Promise((resolve) => window.setTimeout(resolve, 20))
    })
    expect(mB2.result.current.autosave.hasPendingEdits).toBe(false)
    expect(mB2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')
    await act(async () => {
      expect(await mB2.result.current.autosave.flush()).toBe(true)
    })
    expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
    mB2.unmount()
  })

  it('preserves authoritative originalBefore when adopting newer optimistic edits and isolates newer in-flight edits on stale preconditions (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = base.candidates[0].projection_ref?.envelope_revision ?? 1
      const makeWs = (version: number, geneVal: string, notesVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev1 + (version - 1) } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })
      const v1 = makeWs(1, 'BRCA1', 'Initial note')

      // Part A (Finding #1): Mount A starts flush ('MINE') BEFORE unmounting; Mount B opens cached optimistic 'MINE'
      // and edits to 'MINE2'. A receives 409:
      // - If server v2 has 'MINE' (competing save), MUST require confirmation (NOT silently overwrite!).
      // - If server v2 has 'BRCA1' (unrelated field changed), MUST auto-recover 'MINE2' (NOT false conflict!).
      for (const serverV2Gene of ['MINE', 'BRCA1'] as const) {
        vi.resetAllMocks()
        const qc = new QueryClient()
        const createW = (initial: CurationWorkspace) => {
          const Inner = createWrapper(initial)
          return function QueryWrapper({ children }: { children: ReactNode }) {
            return (
              <QueryClientProvider client={qc}>
                <Inner>{children}</Inner>
              </QueryClientProvider>
            )
          }
        }
        const v2 = makeWs(2, serverV2Gene, 'REMOTE_NOTE')
        const v3 = makeWs(3, 'MINE2', 'REMOTE_NOTE')
        const writeA = createDeferred<never>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) return writeA.promise
            return buildEnvelopePatchResponse({
              workspace: v2,
              value: 'MINE2',
              before: 'BRCA1',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
            })
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) return writeA.promise
            return {
              candidate: v3.candidates[0],
              draft: v3.candidates[0].draft,
              action_log_entry: null,
            }
          })
        }
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

        const mA = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 20 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: createW(structuredClone(v1)) },
        )
        act(() => {
          mA.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
        })
        let flushA: Promise<boolean>
        act(() => {
          flushA = mA.result.current.autosave.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(1)
        })
        const cachedWithMine = structuredClone(mA.result.current.context.workspace)
        mA.unmount()

        const mB = renderHook(() => useAutosave({ debounceMs: 20 }), {
          wrapper: createW(cachedWithMine),
        })
        act(() => {
          mB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE2' })
        })
        await act(async () => {
          writeA.reject({ status: 409 })
          await flushA!
          await new Promise((resolve) => window.setTimeout(resolve, 100))
        })

        if (serverV2Gene === 'MINE') {
          expect(calls).toBe(1)
          expect(mB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
            localValue: 'MINE2',
            serverValue: 'MINE',
            needsRefresh: false,
          })
        } else {
          expect(calls).toBe(2)
          expect(mB.result.current.hasConflictsNow()).toBe(false)
          expect(mB.result.current.hasPendingEdits).toBe(false)
        }
        mB.unmount()
      }

      // Part B (Finding #2): Newer IN-FLIGHT edit 'MINE2' on Mount B against stale v1 MUST be isolated
      // when Mount A receives 409, preventing draft retry and beforeunload resend!
      vi.resetAllMocks()
      const qc2 = new QueryClient()
      const createW2 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc2}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const writeA2 = createDeferred<never>()
      const writeB2 = createDeferred<never>()
      let calls2 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          calls2 += 1
          if (calls2 === 1) return writeA2.promise
          if (calls2 === 2) return writeB2.promise
          return Promise.reject(new Error('unexpected extra retry'))
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          calls2 += 1
          if (calls2 === 1) return writeA2.promise
          if (calls2 === 2) return writeB2.promise
          return Promise.reject(new Error('unexpected extra retry'))
        })
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE1' })
      })
      mA2.unmount()

      const mB2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(v1)),
      })
      act(() => {
        mB2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE2' })
      })
      let flushB2: Promise<boolean>
      act(() => {
        flushB2 = mB2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(2)
      })

      await act(async () => {
        writeA2.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 20))
      })
      await act(async () => {
        writeB2.reject(new Error('network down'))
        await flushB2!
      })
      expect(calls2).toBe(2)
      expect(mB2.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE2',
        needsRefresh: true,
      })
      const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
      act(() => {
        window.dispatchEvent(beforeUnloadEvent)
      })
      expect(beforeUnloadEvent.defaultPrevented).toBe(true)
      expect(calls2).toBe(2)
      mB2.unmount()
    }
  })

  it('drains recovered envelope fields during sibling flush, schedules already-hydrated envelope handoffs, and enforces sequence-scoped rejection eligibility', async () => {
    const base = withNotesField(buildEnvelopeWorkspace({}))
    const rev1 = base.candidates[0].projection_ref!.envelope_revision
    const makeWs = (revOffset: number, geneVal: string, notesVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev1 + revOffset },
          draft: {
            ...base.candidates[0].draft,
            version: 1 + revOffset,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol'
                ? { ...f, value: geneVal }
                : f.field_key === 'notes'
                  ? { ...f, value: notesVal }
                  : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs(0, 'BRCA1', 'Initial note')
    const v2NotesSaved = makeWs(1, 'BRCA1', 'SIBLING_NOTE')

    // Part A (Finding #3): Held needsRefresh envelope field verified unchanged by sibling PATCH drains inside flush()!
    vi.resetAllMocks()
    const sentA: string[] = []
    serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
      sentA.push(req.field_path)
      if (sentA.length === 1) throw { status: 409 }
      if (req.field_path === 'notes') {
        return buildEnvelopePatchResponse({
          workspace: v1,
          value: 'SIBLING_NOTE',
          before: 'Initial note',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
          fieldPath: 'notes',
          fieldKey: 'notes',
        })
      }
      return buildEnvelopePatchResponse({
        workspace: v2NotesSaved,
        value: 'RECOVERED_GENE',
        before: 'BRCA1',
        previousRevision: rev1 + 1,
        envelopeRevision: rev1 + 2,
      })
    })
    serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

    const hA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWrapper(structuredClone(v1)),
    })
    act(() => {
      hA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'RECOVERED_GENE' })
    })
    await act(async () => {
      expect(await hA.result.current.flush()).toBe(false)
    })
    expect(hA.result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

    act(() => {
      hA.result.current.queueFieldChange({ field_key: 'notes', value: 'SIBLING_NOTE' })
    })
    await act(async () => {
      expect(await hA.result.current.flush()).toBe(true)
    })
    expect(sentA).toEqual(['gene.symbol', 'notes', 'gene.symbol'])
    expect(hA.result.current.hasPendingEdits).toBe(false)
    hA.unmount()

    // Part B (Finding #4): Already-hydrated two-patch envelope handoff schedules remaining patch automatically!
    vi.resetAllMocks()
    const qcB = new QueryClient()
    const createWB = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qcB}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const firstPatchB = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
    const sentB: string[] = []
    serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
      sentB.push(req.field_path)
      if (sentB.length === 1) return firstPatchB.promise
      return buildEnvelopePatchResponse({
        workspace: makeWs(1, 'GENE_A', 'Initial note'),
        value: 'NOTE_B',
        before: 'Initial note',
        previousRevision: rev1 + 1,
        envelopeRevision: rev1 + 2,
        fieldPath: 'notes',
        fieldKey: 'notes',
      })
    })

    const mA4 = renderHook(() => useAutosave({ debounceMs: 20 }), {
      wrapper: createWB(structuredClone(v1)),
    })
    act(() => {
      mA4.result.current.queueFieldChanges([
        { field_key: 'gene_symbol', value: 'GENE_A' },
        { field_key: 'notes', value: 'NOTE_B' },
      ])
    })
    mA4.unmount()

    const mB4 = renderHook(() => useAutosave({ debounceMs: 20 }), {
      wrapper: createWB(structuredClone(v1)),
    })
    await waitFor(() => {
      expect(sentB).toHaveLength(1)
    })
    await act(async () => {
      firstPatchB.resolve(
        buildEnvelopePatchResponse({
          workspace: v1,
          value: 'GENE_A',
          before: 'BRCA1',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
        }),
      )
    })
    await waitFor(() => {
      expect(sentB).toEqual(['gene.symbol', 'notes'])
      expect(mB4.result.current.hasPendingEdits).toBe(false)
    })
    mB4.unmount()

    // Part C (Finding #5): In-flight duplicate failing offline after 422 does NOT requeue/resend,
    // AND an obsolete 422 does NOT mark a newer successfully saved edit as rejected!
    vi.resetAllMocks()
    const qcC = new QueryClient()
    const createWC = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qcC}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const rejectedErr = Object.assign(new Error('Rule rejected'), { status: 422 })
    const patchA5 = createDeferred<never>()
    const patchB5 = createDeferred<never>()
    let calls5 = 0
    serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
      calls5 += 1
      if (calls5 === 1) return patchA5.promise
      if (calls5 === 2) return patchB5.promise
      return Promise.resolve(
        buildEnvelopePatchResponse({
          workspace: v1,
          value: 'FIXED_VAL',
          before: 'BRCA1',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
        }),
      )
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v1))

    const mA5 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWC(structuredClone(v1)),
    })
    act(() => {
      mA5.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
    })
    mA5.unmount()

    const mB5 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWC(structuredClone(v1)),
    })
    let flushB5: Promise<boolean>
    act(() => {
      flushB5 = mB5.result.current.flush()
    })
    await waitFor(() => {
      expect(calls5).toBe(2)
    })
    await act(async () => {
      patchA5.reject(rejectedErr)
      await new Promise((resolve) => window.setTimeout(resolve, 20))
    })
    await act(async () => {
      patchB5.reject(new Error('offline'))
      await flushB5!
    })
    expect(mB5.result.current.hasPendingEdits).toBe(false)
    const beforeUnloadEvent = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
    act(() => {
      window.dispatchEvent(beforeUnloadEvent)
    })
    expect(calls5).toBe(2)
    mB5.unmount()

    // Newer edit saved on Mount B ignores obsolete predecessor 422!
    vi.resetAllMocks()
    const qcD = new QueryClient()
    const createWD = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qcD}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const oldBadPatch = createDeferred<never>()
    let callsD = 0
    serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
      callsD += 1
      if (callsD === 1) return oldBadPatch.promise
      return Promise.resolve(
        buildEnvelopePatchResponse({
          workspace: v1,
          value: 'GOOD_V2',
          before: 'BRCA1',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
        }),
      )
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v1))

    const mAD = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWD(structuredClone(v1)),
    })
    act(() => {
      mAD.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_OLD' })
    })
    mAD.unmount()

    const mBD = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createWD(structuredClone(v1)),
    })
    act(() => {
      mBD.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'GOOD_V2' })
    })
    await act(async () => {
      expect(await mBD.result.current.flush()).toBe(true)
    })
    await act(async () => {
      oldBadPatch.reject(rejectedErr)
      await new Promise((resolve) => window.setTimeout(resolve, 20))
    })
    expect(mBD.result.current.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(false)
    expect(mBD.result.current.warning).toBeNull()
    mBD.unmount()
  })

  it('preserves authoritative field baselines on reversed 409 order and tracks predecessor in-flight flushes on remount (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string | null, notesVal = 'Initial note'): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // 1A) Reversed 409 order: Mount B gets 409 BEFORE Mount A; v2 independently has 'MINE_1' ->
      // Mount B MUST isolate 'MINE_2' as decision-required (NOT silently overwrite 'MINE_1'!).
      vi.resetAllMocks()
      const qc1 = new QueryClient()
      const createW1 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc1}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const cachedOptimisticV1 = makeWs(rev1, 'MINE_1')
      const v2SameAsMine1 = makeWs(rev1 + 1, 'MINE_1')
      const reqA = createDeferred<never>()
      const reqB = createDeferred<never>()
      let calls1 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          calls1 += 1
          return calls1 === 1 ? reqA.promise : reqB.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          calls1 += 1
          return calls1 === 1 ? reqA.promise : reqB.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2SameAsMine1))

      const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v1)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mA.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(1)
      })
      mA.unmount()

      const mB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(cachedOptimisticV1)),
      })
      // Codex #3: Mount B immediately reports hasPendingEdits=true while Mount A's normal flush is outstanding!
      expect(mB.result.current.hasPendingEdits).toBe(true)

      act(() => {
        mB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = mB.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(2)
      })
      // Mount B gets 409 FIRST (before Mount A!)
      await act(async () => {
        reqB.reject({ status: 409 })
        expect(await flushB!).toBe(false)
      })
      expect(mB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_2',
        serverValue: 'MINE_1',
        needsRefresh: false,
      })
      expect(calls1).toBe(2)
      await act(async () => {
        reqA.reject({ status: 409 })
        await flushA!
      })
      expect(mB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_2',
        serverValue: 'MINE_1',
        needsRefresh: false,
      })
      mB.unmount()

      // 1B) Reversed 409 order when server v2 still has 'BRCA1' -> auto-recovers 'MINE_2' cleanly!
      vi.resetAllMocks()
      const qc2 = new QueryClient()
      const createW2 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc2}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v2UnchangedGene = makeWs(rev1 + 1, 'BRCA1', 'Other curator note')
      const v3SavedMine2 = makeWs(rev1 + 2, 'MINE_2', 'Other curator note')
      const reqA2 = createDeferred<never>()
      const reqB2 = createDeferred<never>()
      let calls2 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          calls2 += 1
          if (calls2 === 1) return reqA2.promise
          if (calls2 === 2) return reqB2.promise
          return Promise.resolve(
            buildEnvelopePatchResponse({
              workspace: v2UnchangedGene,
              value: 'MINE_2',
              before: 'BRCA1',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
            }),
          )
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          calls2 += 1
          if (calls2 === 1) return reqA2.promise
          if (calls2 === 2) return reqB2.promise
          return Promise.resolve({
            candidate: v3SavedMine2.candidates[0],
            draft: v3SavedMine2.candidates[0].draft,
            action_log_entry: null,
          })
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2UnchangedGene))

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA2: Promise<boolean>
      act(() => {
        flushA2 = mA2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(1)
      })
      mA2.unmount()

      const mB2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(cachedOptimisticV1)),
      })
      act(() => {
        mB2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      let flushB2: Promise<boolean>
      act(() => {
        flushB2 = mB2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(2)
      })
      await act(async () => {
        reqB2.reject({ status: 409 })
        expect(await flushB2!).toBe(true)
      })
      expect(calls2).toBe(3)
      expect(mB2.result.current.hasConflicts).toBe(false)
      await act(async () => {
        reqA2.reject({ status: 409 })
        await flushA2!
      })
      expect(mB2.result.current.hasConflicts).toBe(false)
      mB2.unmount()

      // 1C) Codex #3: Remounted clean editor flush() awaits predecessor normal flush and returns false on 409!
      vi.resetAllMocks()
      const qc3 = new QueryClient()
      const createW3 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc3}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v2Remote = makeWs(rev1 + 1, 'REMOTE_V2')
      const reqA3 = createDeferred<never>()
      let calls3 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          calls3 += 1
          return reqA3.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          calls3 += 1
          return reqA3.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2Remote))

      const mA3 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW3(structuredClone(v1)),
      })
      act(() => {
        mA3.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_1' })
      })
      let flushA3: Promise<boolean>
      act(() => {
        flushA3 = mA3.result.current.flush()
      })
      await waitFor(() => {
        expect(calls3).toBe(1)
      })
      mA3.unmount()

      const mB3 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW3(structuredClone(makeWs(rev1, 'LOCAL_1'))),
      })
      expect(mB3.result.current.hasPendingEdits).toBe(true)
      let flushB3Resolved = false
      let flushB3Result: boolean | null = null
      let flushB3: Promise<boolean>
      act(() => {
        flushB3 = mB3.result.current.flush().then((res) => {
          flushB3Resolved = true
          flushB3Result = res
          return res
        })
      })
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 25))
      })
      // Must NOT resolve prematurely while Mount A's normal flush is still in flight!
      expect(flushB3Resolved).toBe(false)

      await act(async () => {
        reqA3.reject({ status: 409 })
        await flushA3!
        await flushB3!
      })
      expect(flushB3Resolved).toBe(true)
      expect(flushB3Result).toBe(false)
      expect(mB3.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_1',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })
      mB3.unmount()
    }
  })

  it('guards against late predecessor 409 replacing newer isolated edits, null originalBefore corruption, and stale in-flight 409 downgrade (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string | null): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })

      // 2A) Codex #2 + Neon #2: Mount A saves MINE_1 (seq 1) and unmounts; Mount B starts saving
      // MINE_2 (seq 2, inFlight), queues MINE_3 (seq 3), external v2 replacement isolates MINE_3
      // (prior.editSeq=3, needsRefresh=false) while MINE_2 is STILL inFlight. Mount A's delayed 409
      // MUST NOT replace MINE_3 with MINE_2 or downgrade needsRefresh!
      vi.resetAllMocks()
      const qcA = new QueryClient()
      const createWA = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcA}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2Remote = makeWs(rev1 + 1, 'REMOTE_V2')
      const reqA = createDeferred<never>()
      const reqB = createDeferred<never>()
      let callsA = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          callsA += 1
          return callsA === 1 ? reqA.promise : reqB.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          callsA += 1
          return callsA === 1 ? reqA.promise : reqB.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2Remote))

      const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWA(structuredClone(v1)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mA.result.current.flush()
      })
      await waitFor(() => {
        expect(callsA).toBe(1)
      })
      mA.unmount()

      const mB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWA(structuredClone(makeWs(rev1, 'MINE_1'))) },
      )
      act(() => {
        mB.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = mB.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(callsA).toBe(2)
      })
      // Queue MINE_3 while MINE_2 is still in flight, then reconcile external v2 -> isolates MINE_3!
      act(() => {
        mB.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_3' })
      })
      act(() => {
        mB.result.current.context.setWorkspace(structuredClone(v2Remote))
      })
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_3',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      // Now Mount A's delayed 409 arrives while MINE_2 is still in flight -> MUST preserve MINE_3!
      await act(async () => {
        reqA.reject({ status: 409 })
        await flushA!
      })
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_3',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })
      // And when Mount B's stale in-flight MINE_2 also returns 409 -> MUST still preserve MINE_3 & needsRefresh=false!
      await act(async () => {
        reqB.reject({ status: 409 })
        await flushB!
      })
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_3',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })
      mB.unmount()

      // 2B) Neon #1A & #1B: Initially null field (originalBefore === null) stays null and
      // already-reconciled v2 conflict is NOT downgraded to needsRefresh=true when stale v1 in-flight 409 arrives!
      vi.resetAllMocks()
      const qcN = new QueryClient()
      const createWN = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcN}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1Empty = makeWs(rev1, null)
      const v2EmptyRemote = makeWs(rev1 + 1, 'REMOTE_FILLED')
      const reqAN = createDeferred<never>()
      const reqBN = createDeferred<never>()
      let callsN = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
          callsN += 1
          return callsN === 1 ? reqAN.promise : reqBN.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(() => {
          callsN += 1
          return callsN === 1 ? reqAN.promise : reqBN.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2EmptyRemote))

      const mAN = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWN(structuredClone(v1Empty)),
      })
      act(() => {
        mAN.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_1' })
      })
      mAN.unmount()

      const mBN = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWN(structuredClone(makeWs(rev1, 'LOCAL_1'))),
      })
      let flushBN: Promise<boolean>
      act(() => {
        flushBN = mBN.result.current.flush()
      })
      await waitFor(() => {
        expect(callsN).toBe(2)
      })
      // Mount A's 409 reconciles to v2 (REMOTE_FILLED, needsRefresh=false, originalBefore=null)
      await act(async () => {
        reqAN.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 25))
      })
      expect(mBN.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_1',
        serverValue: 'REMOTE_FILLED',
        needsRefresh: false,
      })
      // Now Mount B's stale in-flight duplicate at v1 returns 409 -> MUST NOT downgrade needsRefresh!
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('should not refetch'))
      await act(async () => {
        reqBN.reject({ status: 409 })
        expect(await flushBN!).toBe(false)
      })
      expect(mBN.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_1',
        serverValue: 'REMOTE_FILLED',
        needsRefresh: false,
      })
      mBN.unmount()

      // 2C) Neon #1A direct check: priorEntry.originalBefore === null (needsRefresh=true) is NOT
      // overwritten when a second 409 enters isolate*Conflict; subsequent v2 with null
      // auto-recovers cleanly instead of falsely conflicting!
      vi.resetAllMocks()
      const qcNull = new QueryClient()
      const createWNull = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qcNull}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v2StillNull = makeWs(rev1 + 1, null)
      const v3SavedLocal2 = makeWs(rev1 + 2, 'LOCAL_2')
      const reqNullA = createDeferred<never>()
      const reqNullB = createDeferred<never>()
      let callsNull = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          callsNull += 1
          if (callsNull === 1) return reqNullA.promise
          if (callsNull === 2) return reqNullB.promise
          return buildEnvelopePatchResponse({
            workspace: v2StillNull,
            value: 'LOCAL_2',
            before: null,
            previousRevision: rev1 + 1,
            envelopeRevision: rev1 + 2,
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          callsNull += 1
          if (callsNull === 1) return reqNullA.promise
          if (callsNull === 2) return reqNullB.promise
          return {
            candidate: v3SavedLocal2.candidates[0],
            draft: v3SavedLocal2.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('refresh 1 failed'))
        .mockResolvedValueOnce(structuredClone(v2StillNull))

      const mNullA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWNull(structuredClone(v1Empty)),
      })
      act(() => {
        mNullA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_1' })
      })
      let flushNullA: Promise<boolean>
      act(() => {
        flushNullA = mNullA.result.current.flush()
      })
      await waitFor(() => {
        expect(callsNull).toBe(1)
      })
      mNullA.unmount()

      const mNullB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWNull(structuredClone(makeWs(rev1, 'LOCAL_1'))),
      })
      act(() => {
        mNullB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_2' })
      })
      let flushNullB: Promise<boolean>
      act(() => {
        flushNullB = mNullB.result.current.flush()
      })
      await waitFor(() => {
        expect(callsNull).toBe(2)
      })
      // Mount A's 409 fails refresh -> priorEntry is staged with originalBefore: null, needsRefresh: true
      await act(async () => {
        reqNullA.reject({ status: 409 })
        await flushNullA!
      })
      expect(mNullB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_2',
        needsRefresh: true,
      })
      // Mount B's 409 enters isolate*Conflict while priorEntry.originalBefore === null, fetches v2StillNull ->
      // originalBefore MUST stay null so LOCAL_2 auto-recovers and saves on call #3!
      await act(async () => {
        reqNullB.reject({ status: 409 })
        expect(await flushNullB!).toBe(true)
      })
      expect(callsNull).toBe(3)
      expect(mNullB.result.current.hasConflicts).toBe(false)
      mNullB.unmount()
    }
  })

  it('retains a rejected 422 predecessor envelope refresh while a duplicate is in flight and restores server value after offline failure', async () => {
    vi.resetAllMocks()
    const base = withNotesField(buildEnvelopeWorkspace({}))
    const rev1 = base.candidates[0].projection_ref!.envelope_revision
    const makeWs = (geneVal: string): CurationWorkspace => ({
      ...base,
      candidates: [
        {
          ...base.candidates[0],
          draft: {
            ...base.candidates[0].draft,
            version: rev1,
            fields: base.candidates[0].draft.fields.map((f) =>
              f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
            ),
          },
        },
      ],
    })
    const v1 = makeWs('BRCA1')
    const cachedBadV1 = makeWs('BAD_422')
    const qc = new QueryClient()
    const createW = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const patchA = createDeferred<never>()
    const patchB = createDeferred<never>()
    let calls = 0
    serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
      calls += 1
      return calls === 1 ? patchA.promise : patchB.promise
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v1))
    const rejectedErr = Object.assign(new Error('Invalid gene symbol'), { status: 422 })

    const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createW(structuredClone(v1)),
    })
    act(() => {
      mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
    })
    mA.unmount()

    const mB = renderHook(
      () => ({
        autosave: useAutosave({ debounceMs: 60_000 }),
        context: useCurationWorkspaceContext(),
      }),
      { wrapper: createW(structuredClone(cachedBadV1)) },
    )
    let flushB: Promise<boolean>
    act(() => {
      flushB = mB.result.current.autosave.flush()
    })
    await waitFor(() => {
      expect(calls).toBe(2)
    })

    // Mount A receives 422 and fetches authoritative v1 while Mount B's duplicate is STILL in flight.
    await act(async () => {
      patchA.reject(rejectedErr)
      await new Promise((resolve) => window.setTimeout(resolve, 25))
    })
    // Now Mount B's duplicate fails offline and is dropped as already rejected ->
    // buffered authoritative v1 MUST drain and restore 'BRCA1' instead of leaving 'BAD_422' displayed!
    await act(async () => {
      patchB.reject(new Error('offline'))
      expect(await flushB!).toBe(false)
    })
    expect(mB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('BRCA1')
    expect(mB.result.current.autosave.hasPendingEdits).toBe(false)
    expect(mB.result.current.autosave.warning).toContain('Invalid gene symbol')
    mB.unmount()
  })

  it('advances authoritative baselines on 409 recovery and cross-mount own saves without silent overwrites or false conflicts (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string, notesVal = 'Initial note'): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #1): After a non-overlapping 409 retry advances A's request to v2,
      // B remounts at cached optimistic v2 ('MINE_1'), edits to 'MINE_2', and gets 409 first.
      for (const remoteV3 of ['MINE_1', 'BRCA1'] as const) {
        vi.resetAllMocks()
        const qc = new QueryClient()
        const createW = (initial: CurationWorkspace) => {
          const Inner = createWrapper(initial)
          return function QueryWrapper({ children }: { children: ReactNode }) {
            return (
              <QueryClientProvider client={qc}>
                <Inner>{children}</Inner>
              </QueryClientProvider>
            )
          }
        }
        const v1 = makeWs(rev1, 'BRCA1')
        const v2Unchanged = makeWs(rev1 + 1, 'BRCA1', 'Other note')
        const v3Remote = makeWs(rev1 + 2, remoteV3, 'Other note')
        const v4Saved = makeWs(rev1 + 3, 'MINE_2', 'Other note')
        const retryA = createDeferred<never>()
        const reqB = createDeferred<never>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            if (calls === 2) return retryA.promise
            if (calls === 3) return reqB.promise
            return buildEnvelopePatchResponse({
              workspace: v3Remote,
              value: 'MINE_2',
              before: 'BRCA1',
              previousRevision: rev1 + 2,
              envelopeRevision: rev1 + 3,
            })
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            if (calls === 2) return retryA.promise
            if (calls === 3) return reqB.promise
            return {
              candidate: v4Saved.candidates[0],
              draft: v4Saved.candidates[0].draft,
              action_log_entry: null,
            }
          })
        }
        let reads = 0
        serviceMocks.fetchCurationWorkspace.mockImplementation(async () => {
          reads += 1
          return structuredClone(reads === 1 ? v2Unchanged : v3Remote)
        })

        const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createW(structuredClone(v1)),
        })
        act(() => {
          mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
        })
        let flushA: Promise<boolean>
        act(() => {
          flushA = mA.result.current.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(2)
        })
        mA.unmount()

        const mB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createW(structuredClone(makeWs(rev1 + 1, 'MINE_1', 'Other note'))),
        })
        act(() => {
          mB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
        })
        let flushB: Promise<boolean>
        act(() => {
          flushB = mB.result.current.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(3)
        })
        await act(async () => {
          reqB.reject({ status: 409 })
          const resB = await flushB!
          expect(resB).toBe(remoteV3 === 'BRCA1')
        })
        if (remoteV3 === 'MINE_1') {
          expect(calls).toBe(3)
          expect(mB.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
            localValue: 'MINE_2',
            serverValue: 'MINE_1',
            needsRefresh: false,
          })
        } else {
          expect(calls).toBe(4)
          expect(mB.result.current.hasConflicts).toBe(false)
        }
        await act(async () => {
          retryA.reject({ status: 409 })
          await flushA!
        })
        mB.unmount()
      }

      // Part 2 (Codex #4 + Neon #1): Cross-mount own save succeeds (v1 -> v2) while B queued
      // 'MINE_2' on the same field -> MUST advance B's baseline cleanly with ZERO false conflicts!
      vi.resetAllMocks()
      const qc2 = new QueryClient()
      const createW2 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc2}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2Mine1 = makeWs(rev1 + 1, 'MINE_1')
      const v3Mine2 = makeWs(rev1 + 2, 'MINE_2')
      const saveAEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      const saveADraft = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: null
      }>()
      let calls2 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls2 += 1
          if (calls2 === 1) return saveAEnv.promise
          return buildEnvelopePatchResponse({
            workspace: v2Mine1,
            value: 'MINE_2',
            before: 'MINE_1',
            previousRevision: rev1 + 1,
            envelopeRevision: rev1 + 2,
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls2 += 1
          if (calls2 === 1) return saveADraft.promise
          return {
            candidate: v3Mine2.candidates[0],
            draft: v3Mine2.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA2: Promise<boolean>
      act(() => {
        flushA2 = mA2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(1)
      })
      mA2.unmount()

      const mB2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(makeWs(rev1, 'MINE_1'))),
      })
      act(() => {
        mB2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      await act(async () => {
        if (isEnvelope) {
          saveAEnv.resolve(
            buildEnvelopePatchResponse({
              workspace: v1,
              value: 'MINE_1',
              before: 'BRCA1',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
            }),
          )
        } else {
          saveADraft.resolve({
            candidate: v2Mine1.candidates[0],
            draft: v2Mine1.candidates[0].draft,
            action_log_entry: null,
          })
        }
        await flushA2!
      })
      expect(mB2.result.current.hasConflicts).toBe(false)
      await act(async () => {
        expect(await mB2.result.current.flush()).toBe(true)
      })
      expect(calls2).toBe(2)
      expect(mB2.result.current.hasConflicts).toBe(false)
      expect(mB2.result.current.hasPendingEdits).toBe(false)
      mB2.unmount()
    }
  })

  it('tracks recursive recovery drains across remount, flushes same-candidate predecessor handoffs, and fails flush on predecessor 422 rejection (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string, notesVal = 'Initial note'): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #2): Sibling save recovers a needsRefresh field and starts recursive recovery;
      // unmount while recovery is in flight -> successor MUST see hasPendingEdits=true and await recovery!
      vi.resetAllMocks()
      const qc1 = new QueryClient()
      const createW1 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc1}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2Other = makeWs(rev1 + 1, 'BRCA1', 'Other')
      const v3Notes = makeWs(rev1 + 2, 'BRCA1', 'NOTE_B')
      const v4Competing = makeWs(rev1 + 3, 'COMPETING', 'NOTE_B')
      const initialReq = createDeferred<never>()
      const recoveryReq = createDeferred<never>()
      let calls1 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls1 += 1
          if (calls1 === 1) return initialReq.promise
          if (calls1 === 2) {
            return buildEnvelopePatchResponse({
              workspace: v2Other,
              value: 'NOTE_B',
              before: 'Other',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
              fieldPath: 'notes',
              fieldKey: 'notes',
            })
          }
          return recoveryReq.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls1 += 1
          if (calls1 === 1) return initialReq.promise
          if (calls1 === 2) {
            return {
              candidate: v3Notes.candidates[0],
              draft: v3Notes.candidates[0].draft,
              action_log_entry: null,
            }
          }
          return recoveryReq.promise
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('refresh failed'))
        .mockResolvedValueOnce(structuredClone(v4Competing))

      const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v1)),
      })
      act(() => {
        m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_A' })
      })
      m1.unmount()

      const m2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v2Other)),
      })
      act(() => {
        m2.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
      })
      // Late 409 from m1 fails refresh -> gene_symbol is held with needsRefresh=true on m2!
      await act(async () => {
        initialReq.reject({ status: 409 })
        await new Promise((resolve) => window.setTimeout(resolve, 25))
      })
      expect(m2.result.current.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      let flush2: Promise<boolean>
      act(() => {
        flush2 = m2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(3)
      })
      m2.unmount()

      const m3 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v3Notes)),
      })
      expect(m3.result.current.hasPendingEdits).toBe(true)
      let flush3Resolved = false
      let flush3Result: boolean | null = null
      let flush3: Promise<boolean>
      act(() => {
        flush3 = m3.result.current.flush().then((r) => {
          flush3Resolved = true
          flush3Result = r
          return r
        })
      })
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 25))
      })
      expect(flush3Resolved).toBe(false)
      await act(async () => {
        recoveryReq.reject({ status: 409 })
        await flush2!
        await flush3!
      })
      expect(flush3Resolved).toBe(true)
      expect(flush3Result).toBe(false)
      expect(m3.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_A',
        serverValue: 'COMPETING',
        needsRefresh: false,
      })
      m3.unmount()

      // Part 2 (Codex #3 + Neon #2): Mount B flushes sibling 'notes' on candidate-1, awaits Mount A's
      // failing offline 'gene_symbol' on candidate-1 -> Mount B's SAME flush() MUST flush handed-off 'gene_symbol'!
      vi.resetAllMocks()
      const qc2 = new QueryClient()
      const createW2 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc2}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v2NotesOnly = makeWs(rev1 + 1, 'BRCA1', 'NOTE_B')
      const v3Both = makeWs(rev1 + 2, 'MINE_A', 'NOTE_B')
      const reqA2 = createDeferred<never>()
      let calls2 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          calls2 += 1
          if (calls2 === 1) return reqA2.promise
          if (req.field_path === 'notes' || req.field_path === 'fields.notes') {
            return buildEnvelopePatchResponse({
              workspace: v1,
              value: 'NOTE_B',
              before: 'Initial note',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
              fieldPath: 'notes',
              fieldKey: 'notes',
            })
          }
          return buildEnvelopePatchResponse({
            workspace: v2NotesOnly,
            value: 'MINE_A',
            before: 'BRCA1',
            previousRevision: rev1 + 1,
            envelopeRevision: rev1 + 2,
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
          calls2 += 1
          if (calls2 === 1) return reqA2.promise
          if (req.field_changes.some((c: { field_key: string }) => c.field_key === 'notes')) {
            return {
              candidate: v2NotesOnly.candidates[0],
              draft: v2NotesOnly.candidates[0].draft,
              action_log_entry: null,
            }
          }
          return {
            candidate: v3Both.candidates[0],
            draft: v3Both.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }

      const mA2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(v1)),
      })
      act(() => {
        mA2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_A' })
      })
      let flushA2: Promise<boolean>
      act(() => {
        flushA2 = mA2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(1)
      })
      mA2.unmount()

      const mB2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW2(structuredClone(makeWs(rev1, 'MINE_A'))),
      })
      act(() => {
        mB2.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
      })
      let flushB2: Promise<boolean>
      act(() => {
        flushB2 = mB2.result.current.flush()
      })
      await waitFor(() => {
        expect(calls2).toBe(2)
      })
      await act(async () => {
        reqA2.reject(new Error('offline'))
        await flushA2!
        expect(await flushB2!).toBe(true)
      })
      // Must have flushed handed-off gene_symbol='MINE_A' in the SAME flush() call (call #3)!
      expect(calls2).toBe(3)
      expect(mB2.result.current.hasPendingEdits).toBe(false)
      mB2.unmount()
    }

    // Part 3 (Codex #3b): Predecessor 422 rejection during waiting flush MUST make flush() return false!
    vi.resetAllMocks()
    const baseEnv = withNotesField(buildEnvelopeWorkspace({}))
    const rev1 = baseEnv.candidates[0].projection_ref!.envelope_revision
    const qc3 = new QueryClient()
    const createW3 = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc3}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const req422 = createDeferred<never>()
    let calls3 = 0
    serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
      calls3 += 1
      return req422.promise
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(baseEnv))

    const mA3 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createW3(structuredClone(baseEnv)),
    })
    act(() => {
      mA3.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
    })
    let flushA3: Promise<boolean>
    act(() => {
      flushA3 = mA3.result.current.flush()
    })
    await waitFor(() => {
      expect(calls3).toBe(1)
    })
    mA3.unmount()

    const mB3 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createW3(structuredClone(baseEnv)),
    })
    expect(mB3.result.current.hasPendingEdits).toBe(true)
    let flushB3: Promise<boolean>
    act(() => {
      flushB3 = mB3.result.current.flush()
    })
    await act(async () => {
      req422.reject(Object.assign(new Error('rejected'), { status: 422 }))
      await flushA3!
      expect(await flushB3!).toBe(false)
    })
    expect(mB3.result.current.warning).toContain('rejected')
    expect(mB3.result.current.hasPendingEdits).toBe(false)
    expect(rev1).toBeGreaterThan(0)
    mB3.unmount()
  })

  it('preserves newer baselines against delayed older saves and recovers cross-mount in-flight sequential edits in either response order (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string, notesVal = 'Initial note'): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #1): Delayed older save A (v1 -> v2) MUST NOT delete B's newer v2 baseline!
      vi.resetAllMocks()
      const qc1 = new QueryClient()
      const createW1 = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc1}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2Mine1 = makeWs(rev1 + 1, 'MINE_1')
      const v3Mine2Competing = makeWs(rev1 + 2, 'MINE_2')
      const saveAEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      const saveADraft = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: null
      }>()
      const reqB = createDeferred<never>()
      const reqC = createDeferred<never>()
      let calls1 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls1 += 1
          if (calls1 === 1) return saveAEnv.promise
          if (calls1 === 2) return reqB.promise
          return reqC.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls1 += 1
          if (calls1 === 1) return saveADraft.promise
          if (calls1 === 2) return reqB.promise
          return reqC.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v3Mine2Competing))

      const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v1)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mA.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(1)
      })
      mA.unmount()

      // B opens fresh authoritative v2 ('MINE_1'), edits to 'MINE_2', and starts saving.
      const mB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(v2Mine1)),
      })
      act(() => {
        mB.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = mB.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(2)
      })

      // A's delayed v1 -> v2 response arrives -> MUST NOT wipe B's v2 baseline!
      await act(async () => {
        if (isEnvelope) {
          saveAEnv.resolve(
            buildEnvelopePatchResponse({
              workspace: v1,
              value: 'MINE_1',
              before: 'BRCA1',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
            }),
          )
        } else {
          saveADraft.resolve({
            candidate: v2Mine1.candidates[0],
            draft: v2Mine1.candidates[0].draft,
            action_log_entry: null,
          })
        }
        await flushA!
      })
      mB.unmount()

      // C inherits optimistic cached v2 ('MINE_2'), edits to 'MINE_3', gets 409 against competing v3='MINE_2'.
      const mC = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW1(structuredClone(makeWs(rev1 + 1, 'MINE_2'))),
      })
      act(() => {
        mC.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_3' })
      })
      let flushC: Promise<boolean>
      act(() => {
        flushC = mC.result.current.flush()
      })
      await waitFor(() => {
        expect(calls1).toBe(3)
      })
      await act(async () => {
        reqC.reject({ status: 409 })
        expect(await flushC!).toBe(false)
      })
      expect(calls1).toBe(3)
      expect(mC.result.current.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_3',
        serverValue: 'MINE_2',
        needsRefresh: false,
      })
      await act(async () => {
        reqB.reject({ status: 409 })
        await flushB!
      })
      mC.unmount()

      // Part 2 (Codex #3): Cross-mount sequential edit when B's request is ALREADY in flight,
      // tested in BOTH response orderings (A succeeds first vs B gets 409 first)!
      for (const aFirst of [true, false]) {
        vi.resetAllMocks()
        const qcSeq = new QueryClient()
        const createWSeq = (initial: CurationWorkspace) => {
          const Inner = createWrapper(initial)
          return function QueryWrapper({ children }: { children: ReactNode }) {
            return (
              <QueryClientProvider client={qcSeq}>
                <Inner>{children}</Inner>
              </QueryClientProvider>
            )
          }
        }
        const v3Mine2Saved = makeWs(rev1 + 2, 'MINE_2')
        const reqAEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
        const reqADraft = createDeferred<{
          candidate: CurationWorkspace['candidates'][0]
          draft: CurationWorkspace['candidates'][0]['draft']
          action_log_entry: null
        }>()
        const reqBSeq = createDeferred<never>()
        let callsSeq = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            callsSeq += 1
            if (callsSeq === 1) return reqAEnv.promise
            if (callsSeq === 2) return reqBSeq.promise
            return buildEnvelopePatchResponse({
              workspace: v2Mine1,
              value: 'MINE_2',
              before: 'MINE_1',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
            })
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            callsSeq += 1
            if (callsSeq === 1) return reqADraft.promise
            if (callsSeq === 2) return reqBSeq.promise
            return {
              candidate: v3Mine2Saved.candidates[0],
              draft: v3Mine2Saved.candidates[0].draft,
              action_log_entry: null,
            }
          })
        }
        serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2Mine1))

        const mASeq = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createWSeq(structuredClone(v1)),
        })
        act(() => {
          mASeq.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
        })
        let flushASeq: Promise<boolean>
        act(() => {
          flushASeq = mASeq.result.current.flush()
        })
        await waitFor(() => {
          expect(callsSeq).toBe(1)
        })
        mASeq.unmount()

        const mBSeq = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createWSeq(structuredClone(makeWs(rev1, 'MINE_1'))),
        })
        act(() => {
          mBSeq.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
        })
        let flushBSeq: Promise<boolean>
        act(() => {
          flushBSeq = mBSeq.result.current.flush()
        })
        await waitFor(() => {
          expect(callsSeq).toBe(2)
        })

        const resolveA = async () => {
          if (isEnvelope) {
            reqAEnv.resolve(
              buildEnvelopePatchResponse({
                workspace: v1,
                value: 'MINE_1',
                before: 'BRCA1',
                previousRevision: rev1,
                envelopeRevision: rev1 + 1,
              }),
            )
          } else {
            reqADraft.resolve({
              candidate: v2Mine1.candidates[0],
              draft: v2Mine1.candidates[0].draft,
              action_log_entry: null,
            })
          }
          await flushASeq!
        }

        if (aFirst) {
          await act(async () => {
            await resolveA()
          })
          await act(async () => {
            reqBSeq.reject({ status: 409 })
            expect(await flushBSeq!).toBe(true)
          })
          expect(callsSeq).toBe(3)
          expect(mBSeq.result.current.hasConflicts).toBe(false)
          expect(mBSeq.result.current.hasPendingEdits).toBe(false)
        } else {
          await act(async () => {
            reqBSeq.reject({ status: 409 })
            expect(await flushBSeq!).toBe(false)
          })
          expect(mBSeq.result.current.hasConflicts).toBe(true)
          await act(async () => {
            await resolveA()
          })
          // A's confirmation proves v1 -> v2 was our own save -> auto-recovers MINE_2 cleanly!
          expect(mBSeq.result.current.hasConflicts).toBe(false)
          expect(mBSeq.result.current.warning).toBeNull()
          await act(async () => {
            expect(await mBSeq.result.current.flush()).toBe(true)
          })
          expect(callsSeq).toBe(3)
          expect(mBSeq.result.current.hasPendingEdits).toBe(false)
        }
        mBSeq.unmount()
      }
    }
  })

  it('accounts for predecessor failures settling mid-save during sibling flush and preserves active 422 warnings (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string, notesVal = 'Initial note'): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #2a): A fails offline DURING B's sibling save -> B's flush() MUST still flush A's handoff!
      vi.resetAllMocks()
      const qc = new QueryClient()
      const createW = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2NotesOnly = makeWs(rev1 + 1, 'BRCA1', 'NOTE_B')
      const v3Both = makeWs(rev1 + 2, 'MINE_A', 'NOTE_B')
      const reqA = createDeferred<never>()
      const reqBEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      const reqBDraft = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: null
      }>()
      let calls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
          calls += 1
          if (calls === 1) return reqA.promise
          if (req.field_path === 'notes' || req.field_path === 'fields.notes') {
            return reqBEnv.promise
          }
          return buildEnvelopePatchResponse({
            workspace: v2NotesOnly,
            value: 'MINE_A',
            before: 'BRCA1',
            previousRevision: rev1 + 1,
            envelopeRevision: rev1 + 2,
          })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
          calls += 1
          if (calls === 1) return reqA.promise
          if (req.field_changes.some((c: { field_key: string }) => c.field_key === 'notes')) {
            return reqBDraft.promise
          }
          return {
            candidate: v3Both.candidates[0],
            draft: v3Both.candidates[0].draft,
            action_log_entry: null,
          }
        })
      }

      const mA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW(structuredClone(v1)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_A' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mA.result.current.flush()
      })
      await waitFor(() => {
        expect(calls).toBe(1)
      })
      mA.unmount()

      const mB = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createW(structuredClone(makeWs(rev1, 'MINE_A'))),
      })
      act(() => {
        mB.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = mB.result.current.flush()
      })
      await waitFor(() => {
        expect(calls).toBe(2)
      })

      // A fails offline WHILE B's sibling save is STILL in flight (removes itself from hub.inFlightOperations)!
      await act(async () => {
        reqA.reject(new Error('offline'))
        await flushA!
      })
      // Now B's sibling save finishes -> flushB MUST still flush handed-off MINE_A (call #3)!
      await act(async () => {
        if (isEnvelope) {
          reqBEnv.resolve(
            buildEnvelopePatchResponse({
              workspace: v1,
              value: 'NOTE_B',
              before: 'Initial note',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
              fieldPath: 'notes',
              fieldKey: 'notes',
            }),
          )
        } else {
          reqBDraft.resolve({
            candidate: v2NotesOnly.candidates[0],
            draft: v2NotesOnly.candidates[0].draft,
            action_log_entry: null,
          })
        }
        expect(await flushB!).toBe(true)
      })
      expect(calls).toBe(3)
      expect(mB.result.current.hasPendingEdits).toBe(false)
      mB.unmount()
    }

    // Part 2 (Codex #2b): Envelope predecessor 422 settles DURING sibling save -> sibling success MUST
    // preserve rejection warning and waiting flush() MUST return false!
    vi.resetAllMocks()
    const baseEnv = withNotesField(buildEnvelopeWorkspace({}))
    const rev1 = baseEnv.candidates[0].projection_ref!.envelope_revision
    const qc422 = new QueryClient()
    const createW422 = (initial: CurationWorkspace) => {
      const Inner = createWrapper(initial)
      return function QueryWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc422}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }
    const reqA422 = createDeferred<never>()
    const reqB422 = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
    let calls422 = 0
    serviceMocks.patchCurationEnvelopeField.mockImplementation(() => {
      calls422 += 1
      return calls422 === 1 ? reqA422.promise : reqB422.promise
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(baseEnv))

    const mA422 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createW422(structuredClone(baseEnv)),
    })
    act(() => {
      mA422.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
    })
    let flushA422: Promise<boolean>
    act(() => {
      flushA422 = mA422.result.current.flush()
    })
    await waitFor(() => {
      expect(calls422).toBe(1)
    })
    mA422.unmount()

    const mB422 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
      wrapper: createW422(structuredClone(baseEnv)),
    })
    act(() => {
      mB422.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
    })
    let flushB422: Promise<boolean>
    act(() => {
      flushB422 = mB422.result.current.flush()
    })
    await waitFor(() => {
      expect(calls422).toBe(2)
    })

    // Predecessor 422 settles DURING B's sibling save!
    await act(async () => {
      reqA422.reject(Object.assign(new Error('rejected mid-save'), { status: 422 }))
      await flushA422!
    })
    await act(async () => {
      reqB422.resolve(
        buildEnvelopePatchResponse({
          workspace: baseEnv,
          value: 'NOTE_B',
          before: 'Initial note',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
          fieldPath: 'notes',
          fieldKey: 'notes',
        }),
      )
      expect(await flushB422!).toBe(false)
    })
    expect(mB422.result.current.warning).toContain('rejected mid-save')
    mB422.unmount()
  })

  it('never auto-resends after a failed explicit Keep when delayed own-save arrives, and fails same-mount flush on in-flight 422', async () => {
    // Part 1 (Codex #1): Envelope 422 & Draft/Envelope network error on explicit Keep MUST remain held
    // and never auto-promote/resend when A's delayed v1 -> v2 own-save response arrives!
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (rev: number, geneVal: string): CurationWorkspace => ({
        ...base,
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol' ? { ...f, value: geneVal } : f,
              ),
            },
          },
        ],
      })

      vi.resetAllMocks()
      const qc = new QueryClient()
      const createW = (initial: CurationWorkspace) => {
        const Inner = createWrapper(initial)
        return function QueryWrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }
      const v1 = makeWs(rev1, 'BRCA1')
      const v2Mine1 = makeWs(rev1 + 1, 'MINE_1')
      const reqAEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      const reqADraft = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: null
      }>()
      const reqB = createDeferred<never>()
      let calls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls += 1
          if (calls === 1) return reqAEnv.promise
          if (calls === 2) return reqB.promise
          throw Object.assign(new Error('invalid override'), { status: 422 })
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls += 1
          if (calls === 1) return reqADraft.promise
          if (calls === 2) return reqB.promise
          throw new Error('network error on keep')
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(v2Mine1))

      const mA = renderHook(() => useAutosave({ debounceMs: 50 }), {
        wrapper: createW(structuredClone(v1)),
      })
      act(() => {
        mA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_1' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = mA.result.current.flush()
      })
      await waitFor(() => {
        expect(calls).toBe(1)
      })
      mA.unmount()

      const mB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 50 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createW(structuredClone(makeWs(rev1, 'MINE_1'))) },
      )
      act(() => {
        mB.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_2' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = mB.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(calls).toBe(2)
      })
      await act(async () => {
        reqB.reject({ status: 409 })
        expect(await flushB!).toBe(false)
      })
      expect(mB.result.current.autosave.hasConflicts).toBe(true)

      // Curator explicitly clicks Keep with a revised value -> fails (422 for envelope, offline for draft).
      await act(async () => {
        expect(
          await mB.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol', {
            field_key: 'gene_symbol',
            value: 'EDITED_IN_DIALOG',
          }),
        ).toBe(false)
      })
      expect(calls).toBe(3)
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'EDITED_IN_DIALOG',
        serverValue: 'MINE_1',
        needsRefresh: false,
      })

      // Now A's delayed v1 -> v2 own-save succeeds -> MUST NOT auto-promote or auto-resend the failed Keep!
      await act(async () => {
        if (isEnvelope) {
          reqAEnv.resolve(
            buildEnvelopePatchResponse({
              workspace: v1,
              value: 'MINE_1',
              before: 'BRCA1',
              previousRevision: rev1,
              envelopeRevision: rev1 + 1,
            }),
          )
        } else {
          reqADraft.resolve({
            candidate: v2Mine1.candidates[0],
            draft: v2Mine1.candidates[0].draft,
            action_log_entry: null,
          })
        }
        await flushA!
      })
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 120))
      })
      expect(calls).toBe(3)
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'EDITED_IN_DIALOG',
        serverValue: 'MINE_1',
        needsRefresh: false,
      })
      expect(mB.result.current.context.activeCandidate?.draft.fields[0].value).toBe('EDITED_IN_DIALOG')
      mB.unmount()
    }

    // Part 2 (Codex #3): Same-mount flush() waiting on an in-flight debounced envelope autosave
    // that gets 422 MUST return false — standalone, with pending sibling, AND when sibling debounce
    // has already expired and chained behind the first PATCH!
    for (const mode of ['standalone', 'siblingPending', 'siblingDebounceExpired'] as const) {
      vi.resetAllMocks()
      const baseEnv = withNotesField(buildEnvelopeWorkspace({}))
      const rev1 = baseEnv.candidates[0].projection_ref!.envelope_revision
      const firstPatch = createDeferred<never>()
      let calls = 0
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
        calls += 1
        if (calls === 1) return firstPatch.promise
        return buildEnvelopePatchResponse({
          workspace: baseEnv,
          value: String(req.value ?? 'NOTE_B'),
          before: 'Initial note',
          previousRevision: rev1,
          envelopeRevision: rev1 + 1,
          fieldPath: 'notes',
          fieldKey: 'notes',
        })
      })
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(structuredClone(baseEnv))

      const hook = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createWrapper(structuredClone(baseEnv)),
      })
      act(() => {
        hook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_422' })
      })
      await waitFor(() => {
        expect(calls).toBe(1)
      })
      if (mode !== 'standalone') {
        act(() => {
          hook.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
        })
      }
      if (mode === 'siblingDebounceExpired') {
        // Wait for sibling debounce to fire and chain behind firstPatch BEFORE flush() is called!
        await act(async () => {
          await new Promise((resolve) => window.setTimeout(resolve, 45))
        })
      }
      let waitingFlush: Promise<boolean>
      act(() => {
        waitingFlush = hook.result.current.flush()
      })
      await act(async () => {
        firstPatch.reject(Object.assign(new Error('rejected locally'), { status: 422 }))
        expect(await waitingFlush!).toBe(false)
      })
      expect(hook.result.current.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(true)
      expect(hook.result.current.warning).toContain('rejected locally')
      if (mode !== 'standalone') {
        expect(calls).toBe(2)
      }
      hook.unmount()
    }

    // Control: transient offline failure on A subsequently recovered by a chained sibling save
    // on the same candidate MUST still allow flush() to return true!
    {
      vi.resetAllMocks()
      const baseEnv = withNotesField(buildEnvelopeWorkspace({}))
      const rev1 = baseEnv.candidates[0].projection_ref!.envelope_revision
      const firstOfflinePatch = createDeferred<never>()
      let calls = 0
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
        calls += 1
        if (calls === 1) return firstOfflinePatch.promise
        if (req.field_path === 'fields.gene_symbol' || req.value === 'RECOVERED_A') {
          return buildEnvelopePatchResponse({
            workspace: baseEnv,
            value: 'RECOVERED_A',
            before: 'BRCA1',
            previousRevision: rev1,
            envelopeRevision: rev1 + 1,
          })
        }
        return buildEnvelopePatchResponse({
          workspace: baseEnv,
          value: 'NOTE_B',
          before: 'Initial note',
          previousRevision: rev1 + 1,
          envelopeRevision: rev1 + 2,
          fieldPath: 'notes',
          fieldKey: 'notes',
        })
      })

      const hook = renderHook(() => useAutosave({ debounceMs: 20 }), {
        wrapper: createWrapper(structuredClone(baseEnv)),
      })
      act(() => {
        hook.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'RECOVERED_A' })
      })
      await waitFor(() => {
        expect(calls).toBe(1)
      })
      act(() => {
        hook.result.current.queueFieldChange({ field_key: 'notes', value: 'NOTE_B' })
      })
      await act(async () => {
        await new Promise((resolve) => window.setTimeout(resolve, 45))
      })
      let waitingFlush: Promise<boolean>
      act(() => {
        waitingFlush = hook.result.current.flush()
      })
      await act(async () => {
        firstOfflinePatch.reject(new Error('transient offline'))
        expect(await waitingFlush!).toBe(true)
      })
      expect(calls).toBe(3)
      expect(hook.result.current.hasPendingEdits).toBe(false)
      hook.unmount()
    }
  })

  it('prevents delayed conflict/retry refreshes from regressing a newer workspace and restores v4 server value when a delayed Keep v3 response arrives (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (
        rev: number,
        geneVal: string,
        notesVal: string,
        extraActionIds: string[] = [],
      ): CurationWorkspace => ({
        ...base,
        action_log: [
          ...base.action_log,
          ...extraActionIds.map((action_id) => ({
            action_id,
            session_id: base.session.session_id,
            candidate_id: 'candidate-1',
            action_type: 'candidate_updated' as const,
            actor_type: 'user' as const,
            actor: { actor_id: 'curator-1', display_name: 'Curator' },
            occurred_at: '2026-03-21T10:00:00Z',
            previous_session_status: null,
            new_session_status: null,
            previous_candidate_status: null,
            new_candidate_status: null,
            changed_field_keys: ['gene_symbol'],
            evidence_anchor_ids: [],
            message: 'Updated',
            metadata: {},
          })),
        ],
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #1): Delayed initial 409 refresh (v2) AND delayed Retry refresh (v2)
      // MUST NOT regress an external v3 workspace!
      for (const testRetry of [false, true]) {
        vi.resetAllMocks()
        const v1 = makeWs(rev1, 'BRCA1', 'Notes v1')
        const v2 = makeWs(rev1 + 1, 'REMOTE_V2', 'Notes v2')
        const v3 = makeWs(rev1 + 2, 'REMOTE_V3', 'Notes v3')
        const delayedGet = createDeferred<CurationWorkspace>()
        const nextSavePayloads: Array<Record<string, unknown>> = []
        if (isEnvelope) {
          let patchCount = 0
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
            patchCount += 1
            nextSavePayloads.push(req as unknown as Record<string, unknown>)
            if (patchCount === 1) throw { status: 409 }
            return buildEnvelopePatchResponse({
              workspace: v3,
              value: String(req.value ?? 'Notes v4'),
              before: String(req.before ?? 'Notes v3'),
              previousRevision: rev1 + 2,
              envelopeRevision: rev1 + 3,
              fieldPath: 'notes',
              fieldKey: 'notes',
            })
          })
        } else {
          let draftCount = 0
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
            draftCount += 1
            nextSavePayloads.push(req as unknown as Record<string, unknown>)
            if (draftCount === 1) throw { status: 409 }
            const v4 = makeWs(rev1 + 3, 'REMOTE_V3', 'Notes v4')
            return {
              candidate: v4.candidates[0],
              draft: v4.candidates[0].draft,
              action_log_entry: null,
            }
          })
        }
        if (testRetry) {
          serviceMocks.fetchCurationWorkspace
            .mockRejectedValueOnce(new Error('initial refresh failed'))
            .mockImplementationOnce(() => delayedGet.promise)
        } else {
          serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => delayedGet.promise)
        }

        const hook = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: createWrapper(structuredClone(v1)) },
        )
        act(() => {
          hook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
        })
        let opPromise: Promise<boolean>
        if (testRetry) {
          await act(async () => {
            expect(await hook.result.current.autosave.flush()).toBe(false)
          })
          expect(hook.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)
          act(() => {
            opPromise = hook.result.current.autosave.refreshFieldConflict('candidate-1', 'gene_symbol')
          })
        } else {
          act(() => {
            opPromise = hook.result.current.autosave.flush()
          })
        }
        await waitFor(() => {
          expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(testRetry ? 2 : 1)
        })

        // External v3 arrives BEFORE the delayed v2 refresh resolves!
        act(() => {
          hook.result.current.context.setWorkspace(structuredClone(v3))
        })
        await act(async () => {
          delayedGet.resolve(structuredClone(v2))
          await opPromise!
        })

        // Discard A -> workspace MUST remain at v3 with both A='REMOTE_V3' and B='Notes v3'!
        await act(async () => {
          expect(await hook.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
        })
        expect(hook.result.current.context.activeCandidate?.draft.version).toBe(rev1 + 2)
        expect(hook.result.current.context.activeCandidate?.draft.fields[0].value).toBe('REMOTE_V3')
        expect(hook.result.current.context.activeCandidate?.draft.fields[1].value).toBe('Notes v3')

        // Next save on B MUST send v3 preconditions and v3 before value!
        act(() => {
          hook.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'Notes v4' })
        })
        await act(async () => {
          expect(await hook.result.current.autosave.flush()).toBe(true)
        })
        const lastPayload = nextSavePayloads.at(-1)!
        if (isEnvelope) {
          expect(lastPayload).toMatchObject({ expected_revision: rev1 + 2, before: 'Notes v3', value: 'Notes v4' })
        } else {
          expect(lastPayload).toMatchObject({ expected_version: rev1 + 2 })
        }
        hook.unmount()
      }

      // Part 2 (Codex #2): Delayed successful Keep response (v3) arriving AFTER external v4 replacement
      // (including v3's action-log entry) MUST restore v4's authoritative field value instead of
      // leaving the obsolete local Keep value displayed as saved!
      vi.resetAllMocks()
      const v1 = makeWs(rev1, 'BRCA1', 'Notes v1')
      const v2 = makeWs(rev1 + 1, 'REMOTE_V2', 'Notes v1')
      const v3Keep = makeWs(rev1 + 2, 'KEEP_LOCAL', 'Notes v1', ['act-keep-v3'])
      const v4AfterKeep = makeWs(rev1 + 3, 'OTHER_CURATOR_V4', 'Notes v1', ['act-keep-v3', 'act-v4'])
      const delayedKeepEnv = createDeferred<
        Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
          action_log_entry: CurationWorkspace['action_log'][0] | null
        }
      >()
      const delayedKeepDraft = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: CurationWorkspace['action_log'][0]
      }>()
      let keepCalls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          keepCalls += 1
          if (keepCalls === 1) throw { status: 409 }
          return delayedKeepEnv.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          keepCalls += 1
          if (keepCalls === 1) throw { status: 409 }
          return delayedKeepDraft.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))

      const hook2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1)) },
      )
      act(() => {
        hook2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'KEEP_LOCAL' })
      })
      await act(async () => {
        expect(await hook2.result.current.autosave.flush()).toBe(false)
      })
      expect(hook2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'KEEP_LOCAL',
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      let confirmPromise: Promise<boolean>
      act(() => {
        confirmPromise = hook2.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(keepCalls).toBe(2)
      })

      // External v4 arrives (including Keep's v3 action-log entry) BEFORE delayed Keep v3 response!
      act(() => {
        hook2.result.current.context.setWorkspace(structuredClone(v4AfterKeep))
      })
      await act(async () => {
        if (isEnvelope) {
          const envRes = buildEnvelopePatchResponse({
            workspace: v2,
            value: 'KEEP_LOCAL',
            before: 'REMOTE_V2',
            previousRevision: rev1 + 1,
            envelopeRevision: rev1 + 2,
          })
          delayedKeepEnv.resolve({
            ...envRes,
            action_log_entry: v3Keep.action_log.at(-1)!,
          })
        } else {
          delayedKeepDraft.resolve({
            candidate: v3Keep.candidates[0],
            draft: v3Keep.candidates[0].draft,
            action_log_entry: v3Keep.action_log.at(-1)!,
          })
        }
        expect(await confirmPromise!).toBe(true)
      })

      // MUST display v4's authoritative 'OTHER_CURATOR_V4' (NOT obsolete 'KEEP_LOCAL') and keep version v4!
      expect(hook2.result.current.context.activeCandidate?.draft.version).toBe(rev1 + 3)
      expect(hook2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('OTHER_CURATOR_V4')
      expect(hook2.result.current.autosave.hasConflicts).toBe(false)
      expect(hook2.result.current.autosave.hasPendingEdits).toBe(false)
      expect(hook2.result.current.autosave.warning).toBeNull()
      hook2.unmount()
    }
  })

  it('restores newer server values on buffered unmounted Keep/Discard replay and honors fresher React Query cache before effects flush (draft & envelope)', async () => {
    for (const isEnvelope of [false, true]) {
      const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
      const makeWs = (
        rev: number,
        geneVal: string,
        notesVal: string,
        extraActionIds: string[] = [],
      ): CurationWorkspace => ({
        ...base,
        action_log: [
          ...base.action_log,
          ...extraActionIds.map((action_id) => ({
            action_id,
            session_id: base.session.session_id,
            candidate_id: 'candidate-1',
            action_type: 'candidate_updated' as const,
            actor_type: 'user' as const,
            actor: { actor_id: 'curator-1', display_name: 'Curator' },
            occurred_at: '2026-03-21T10:00:00Z',
            previous_session_status: null,
            new_session_status: null,
            previous_candidate_status: null,
            new_candidate_status: null,
            changed_field_keys: ['gene_symbol'],
            evidence_anchor_ids: [],
            message: 'Updated',
            metadata: {},
          })),
        ],
        candidates: [
          {
            ...base.candidates[0],
            ...(isEnvelope
              ? { projection_ref: { ...base.candidates[0].projection_ref!, envelope_revision: rev } }
              : {}),
            draft: {
              ...base.candidates[0].draft,
              version: rev,
              fields: base.candidates[0].draft.fields.map((f) =>
                f.field_key === 'gene_symbol'
                  ? { ...f, value: geneVal }
                  : f.field_key === 'notes'
                    ? { ...f, value: notesVal }
                    : f,
              ),
            },
          },
        ],
      })

      // Part 1 (Codex #1): Buffered Keep (v3) and buffered Discard (v2) settling while NO editor is
      // mounted (hub.activeListener === null) after external v4/v3 arrived -> remounted editor MUST
      // restore v4/v3 authoritative field value instead of leaving obsolete Keep/discarded value displayed!
      for (const mode of ['keep', 'discard'] as const) {
        vi.resetAllMocks()
        const qc = new QueryClient()
        const wsKey = ['curation-workspace', base.session.session_id] as const
        const v1 = makeWs(rev1, 'BRCA1', 'Notes v1')
        const v2 = makeWs(rev1 + 1, 'REMOTE_V2', 'Notes v1')
        const v3Keep = makeWs(rev1 + 2, 'LOCAL_A', 'Notes v1', ['act-keep-v3'])
        const v4Newer = makeWs(rev1 + 3, 'OTHER_V4', 'Notes v1', ['act-keep-v3', 'act-v4'])
        qc.setQueryData(wsKey, structuredClone(v1))

        const createCachedWrapper = () =>
          function CachedPageWrapper({ children }: { children: ReactNode }) {
            const [ws, setWs] = useState<CurationWorkspace>(
              () => qc.getQueryData<CurationWorkspace>(wsKey)!,
            )
            const setWorkspaceSynced = useCallback(
              (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
                setWs((cur) => {
                  const resolved = typeof next === 'function' ? next(cur) : next
                  qc.setQueryData(wsKey, resolved)
                  return resolved
                })
              },
              [],
            )
            const value = useMemo(
              () => ({
                workspace: ws,
                setWorkspace: setWorkspaceSynced,
                session: ws.session,
                candidates: ws.candidates,
                activeCandidateId: 'candidate-1',
                activeCandidate: ws.candidates[0] ?? null,
                setActiveCandidate: vi.fn(),
              }),
              [setWorkspaceSynced, ws],
            )
            return (
              <QueryClientProvider client={qc}>
                <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
              </QueryClientProvider>
            )
          }

        const delayedKeepEnv = createDeferred<
          Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
            action_log_entry: CurationWorkspace['action_log'][0] | null
          }
        >()
        const delayedKeepDraft = createDeferred<{
          candidate: CurationWorkspace['candidates'][0]
          draft: CurationWorkspace['candidates'][0]['draft']
          action_log_entry: CurationWorkspace['action_log'][0]
        }>()
        const delayedDiscardGet = createDeferred<CurationWorkspace>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedKeepEnv.promise
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedKeepDraft.promise
          })
        }
        if (mode === 'keep') {
          serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))
        } else {
          serviceMocks.fetchCurationWorkspace
            .mockRejectedValueOnce(new Error('initial refresh failed'))
            .mockImplementationOnce(() => delayedDiscardGet.promise)
        }

        const m1 = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: createCachedWrapper() },
        )
        act(() => {
          m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
        })
        await act(async () => {
          expect(await m1.result.current.autosave.flush()).toBe(false)
        })

        let pendingOp: Promise<boolean>
        if (mode === 'keep') {
          act(() => {
            pendingOp = m1.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')
          })
          await waitFor(() => {
            expect(calls).toBe(2)
          })
        } else {
          act(() => {
            pendingOp = m1.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
          })
          await waitFor(() => {
            expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
          })
        }

        // External v4 arrives while Keep/Discard is still in flight, then m1 unmounts!
        act(() => {
          m1.result.current.context.setWorkspace(structuredClone(v4Newer))
        })
        m1.unmount()

        // Delayed Keep (v3) / Discard (v2) completes while NO editor is mounted (hub.activeListener === null)!
        await act(async () => {
          if (mode === 'keep') {
            if (isEnvelope) {
              const envRes = buildEnvelopePatchResponse({
                workspace: v2,
                value: 'LOCAL_A',
                before: 'REMOTE_V2',
                previousRevision: rev1 + 1,
                envelopeRevision: rev1 + 2,
              })
              delayedKeepEnv.resolve({
                ...envRes,
                action_log_entry: v3Keep.action_log.at(-1)!,
              })
            } else {
              delayedKeepDraft.resolve({
                candidate: v3Keep.candidates[0],
                draft: v3Keep.candidates[0].draft,
                action_log_entry: v3Keep.action_log.at(-1)!,
              })
            }
          } else {
            delayedDiscardGet.resolve(structuredClone(v2))
          }
          await pendingOp!
        })

        // Remount using cached workspace (which still has optimistic LOCAL_A at v4) ->
        // MUST replay buffered resolution and restore 'OTHER_V4'!
        const m2 = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: createCachedWrapper() },
        )
        expect(m2.result.current.context.activeCandidate?.draft.version).toBe(rev1 + 3)
        expect(m2.result.current.context.activeCandidate?.draft.fields[0].value).toBe('OTHER_V4')
        expect(m2.result.current.autosave.hasConflicts).toBe(false)
        expect(m2.result.current.autosave.hasPendingEdits).toBe(false)
        m2.unmount()
      }

      // Part 2 (Codex #2): React Query cache updated to v3 (competing) via fetchQuery BEFORE
      // React flushes effects, while delayed v2 refresh (unchanged field) resolves first ->
      // MUST NOT regress to v2 and MUST NOT auto-resend competing edit at v2!
      vi.resetAllMocks()
      const qcRQ = new QueryClient()
      const wsKeyRQ = ['curation-workspace', base.session.session_id] as const
      const v1 = makeWs(rev1, 'BRCA1', 'Notes v1')
      const v2UnchangedA = makeWs(rev1 + 1, 'BRCA1', 'Notes v2')
      const v3CompetingA = makeWs(rev1 + 2, 'COMPETING_V3', 'Notes v3')
      qcRQ.setQueryData(wsKeyRQ, structuredClone(v1))

      const createRQWrapper = () =>
        function RQWrapper({ children }: { children: ReactNode }) {
          const [ws, setWs] = useState<CurationWorkspace>(
            () => qcRQ.getQueryData<CurationWorkspace>(wsKeyRQ)!,
          )
          const setWorkspaceSynced = useCallback(
            (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
              setWs((cur) => {
                const resolved = typeof next === 'function' ? next(cur) : next
                qcRQ.setQueryData(wsKeyRQ, resolved)
                return resolved
              })
            },
            [],
          )
          const value = useMemo(
            () => ({
              workspace: ws,
              setWorkspace: setWorkspaceSynced,
              session: ws.session,
              candidates: ws.candidates,
              activeCandidateId: 'candidate-1',
              activeCandidate: ws.candidates[0] ?? null,
              setActiveCandidate: vi.fn(),
            }),
            [setWorkspaceSynced, ws],
          )
          return (
            <QueryClientProvider client={qcRQ}>
              <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
            </QueryClientProvider>
          )
        }

      const delayedV2Get = createDeferred<CurationWorkspace>()
      let rqCalls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          rqCalls += 1
          throw { status: 409 }
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          rqCalls += 1
          throw { status: 409 }
        })
      }
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => delayedV2Get.promise)

      const mRQ = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createRQWrapper() },
      )
      act(() => {
        mRQ.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
      })
      let flushRQ: Promise<boolean>
      act(() => {
        flushRQ = mRQ.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })

      // Populate React Query cache with v3 (via fetchQuery) WITHOUT flushing React effects first,
      // then resolve delayed v2 refresh -> MUST NOT regress cache or auto-resend at v2!
      await act(async () => {
        await qcRQ.fetchQuery({
          queryKey: wsKeyRQ,
          queryFn: async () => structuredClone(v3CompetingA),
        })
        delayedV2Get.resolve(structuredClone(v2UnchangedA))
        expect(await flushRQ!).toBe(false)
      })
      expect(rqCalls).toBe(1)
      expect(qcRQ.getQueryData<CurationWorkspace>(wsKeyRQ)?.candidates[0].draft.version).toBe(rev1 + 2)
      expect(mRQ.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      // Once React delivers the cached v3 workspace, conflict reconciles cleanly against COMPETING_V3!
      act(() => {
        mRQ.result.current.context.setWorkspace(qcRQ.getQueryData<CurationWorkspace>(wsKeyRQ)!)
      })
      expect(mRQ.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'LOCAL_A',
        serverValue: 'COMPETING_V3',
        needsRefresh: false,
      })
      expect(rqCalls).toBe(1)
      mRQ.unmount()
    }
  })

  it('never overwrites a fresh v5 remount or pre-effect React Query v4 cache with stale Keep restore snapshots (draft & envelope)', async () => {
    const makeCachedWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      fallbackWs: CurationWorkspace,
    ) =>
      function CachedWrapper({ children }: { children: ReactNode }) {
        const [ws, setWs] = useState<CurationWorkspace>(
          () => qc.getQueryData<CurationWorkspace>(wsKey) ?? structuredClone(fallbackWs),
        )
        const setWorkspaceSynced = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            setWs((cur) => {
              const resolved = typeof next === 'function' ? next(cur) : next
              qc.setQueryData(wsKey, resolved)
              return resolved
            })
          },
          [],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace: setWorkspaceSynced,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspaceSynced, ws],
        )
        return (
          <QueryClientProvider client={qc}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }

    for (const mode of ['draft', 'envelope'] as const) {
      vi.resetAllMocks()
      const isEnvelope = mode === 'envelope'
      const buildBase = (suffix: string) => {
        const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r20-${mode}-${suffix}`
        raw.session.session_id = sid
        raw.candidates[0].session_id = sid
        return raw
      }
      const withRev = (ws: CurationWorkspace, version: number, symbol: string, notes = 'init'): CurationWorkspace => {
        const next = structuredClone(ws)
        next.candidates[0].draft.version = version
        if (next.candidates[0].projection_ref) {
          next.candidates[0].projection_ref.envelope_revision = version
        }
        for (const f of next.candidates[0].draft.fields) {
          if (f.field_key === 'gene_symbol') f.value = symbol
          if (f.field_key === 'notes') f.value = notes
        }
        return next
      }

      // --- Part A: Buffered Keep at v4 MUST NOT overwrite fresh v5 workspace on remount ---
      const baseA = buildBase('fresh-remount')
      const sidA = baseA.session.session_id
      const rev1 = isEnvelope ? baseA.candidates[0].projection_ref!.envelope_revision : 1
      const v1 = withRev(baseA, rev1, 'APOE')
      const v2 = withRev(baseA, rev1 + 1, 'REMOTE_V2')
      const v3Ws = withRev(baseA, rev1 + 2, 'LOCAL_A')
      const v4 = withRev(baseA, rev1 + 3, 'OTHER_V4', 'notes4')
      const v5 = withRev(baseA, rev1 + 4, 'REMOTE_V5', 'notes5')

      const qcA = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKeyA = ['curation-workspace', sidA] as const
      qcA.setQueryData(wsKeyA, structuredClone(v1))

      const delayedKeepEnvA = createDeferred<
        Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
          action_log_entry: CurationWorkspace['action_log'][0] | null
        }
      >()
      const delayedKeepDraftA = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: CurationWorkspace['action_log'][0] | null
      }>()
      let callsA = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          callsA += 1
          if (callsA === 1) throw { status: 409 }
          return delayedKeepEnvA.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          callsA += 1
          if (callsA === 1) throw { status: 409 }
          return delayedKeepDraftA.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))

      const mA1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcA, wsKeyA, v1) },
      )
      act(() => {
        mA1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
      })
      await act(async () => {
        expect(await mA1.result.current.autosave.flush()).toBe(false)
      })
      let keepA: Promise<boolean>
      act(() => {
        keepA = mA1.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(callsA).toBe(2)
      })
      act(() => {
        mA1.result.current.context.setWorkspace(structuredClone(v4))
      })
      mA1.unmount()

      await act(async () => {
        if (isEnvelope) {
          delayedKeepEnvA.resolve(
            buildEnvelopePatchResponse({
              workspace: v2,
              value: 'LOCAL_A',
              before: 'REMOTE_V2',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
            }),
          )
        } else {
          delayedKeepDraftA.resolve({
            candidate: v3Ws.candidates[0],
            draft: v3Ws.candidates[0].draft,
            action_log_entry: null,
          })
        }
        expect(await keepA!).toBe(true)
      })

      qcA.setQueryData(wsKeyA, structuredClone(v5))
      const mA2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcA, wsKeyA, v5) },
      )
      expect(
        mA2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('REMOTE_V5')
      expect(mA2.result.current.autosave.hasConflicts).toBe(false)
      await act(async () => {
        expect(await mA2.result.current.autosave.flush()).toBe(true)
      })
      mA2.unmount()

      // --- Part D: Live predecessor Keep handoff when React Query advances to v4 before effects run ---
      vi.resetAllMocks()
      const baseD = buildBase('live-keep-cache-advance')
      const sidD = baseD.session.session_id
      const dV1 = withRev(baseD, rev1, 'APOE')
      const dV2 = withRev(baseD, rev1 + 1, 'REMOTE_V2')
      const dV3 = withRev(baseD, rev1 + 2, 'LOCAL_D')
      const dV4 = withRev(baseD, rev1 + 3, 'REMOTE_V4')
      const qcD = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKeyD = ['curation-workspace', sidD] as const
      qcD.setQueryData(wsKeyD, structuredClone(dV1))
      const delayedKeepEnvD = createDeferred<
        Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
          action_log_entry: CurationWorkspace['action_log'][0] | null
        }
      >()
      const delayedKeepDraftD = createDeferred<{
        candidate: CurationWorkspace['candidates'][0]
        draft: CurationWorkspace['candidates'][0]['draft']
        action_log_entry: CurationWorkspace['action_log'][0] | null
      }>()
      let callsD = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          callsD += 1
          if (callsD === 1) throw { status: 409 }
          return delayedKeepEnvD.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          callsD += 1
          if (callsD === 1) throw { status: 409 }
          return delayedKeepDraftD.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(dV2))

      const mD1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcD, wsKeyD, dV1) },
      )
      act(() => {
        mD1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_D' })
      })
      await act(async () => {
        expect(await mD1.result.current.autosave.flush()).toBe(false)
      })
      let keepD: Promise<boolean>
      act(() => {
        keepD = mD1.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(callsD).toBe(2)
      })
      mD1.unmount()

      const mD2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcD, wsKeyD, dV2) },
      )
      expect(mD2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      await act(async () => {
        await qcD.fetchQuery({
          queryKey: wsKeyD,
          queryFn: async () => structuredClone(dV4),
        })
        if (isEnvelope) {
          delayedKeepEnvD.resolve(
            buildEnvelopePatchResponse({
              workspace: dV2,
              value: 'LOCAL_D',
              before: 'REMOTE_V2',
              previousRevision: rev1 + 1,
              envelopeRevision: rev1 + 2,
            }),
          )
        } else {
          delayedKeepDraftD.resolve({
            candidate: dV3.candidates[0],
            draft: dV3.candidates[0].draft,
            action_log_entry: null,
          })
        }
        expect(await keepD!).toBe(true)
      })
      expect(
        qcD
          .getQueryData<CurationWorkspace>(wsKeyD)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('REMOTE_V4')
      expect(mD2.result.current.autosave.hasConflicts).toBe(false)
      mD2.unmount()
    }
  })

  it('guards ordinary Discard against pre-effect React Query cache advance and buffers unmounted ordinary Discards (draft & envelope)', async () => {
    const makeCachedWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      fallbackWs: CurationWorkspace,
    ) =>
      function CachedWrapper({ children }: { children: ReactNode }) {
        const [ws, setWs] = useState<CurationWorkspace>(
          () => qc.getQueryData<CurationWorkspace>(wsKey) ?? structuredClone(fallbackWs),
        )
        const setWorkspaceSynced = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            setWs((cur) => {
              const resolved = typeof next === 'function' ? next(cur) : next
              qc.setQueryData(wsKey, resolved)
              return resolved
            })
          },
          [],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace: setWorkspaceSynced,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspaceSynced, ws],
        )
        return (
          <QueryClientProvider client={qc}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }

    for (const mode of ['draft', 'envelope'] as const) {
      const isEnvelope = mode === 'envelope'
      const buildBase = (suffix: string) => {
        const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r20-disc-${mode}-${suffix}`
        raw.session.session_id = sid
        raw.candidates[0].session_id = sid
        return raw
      }
      const withRev = (ws: CurationWorkspace, version: number, symbol: string, notes = 'init'): CurationWorkspace => {
        const next = structuredClone(ws)
        next.candidates[0].draft.version = version
        if (next.candidates[0].projection_ref) {
          next.candidates[0].projection_ref.envelope_revision = version
        }
        for (const f of next.candidates[0].draft.fields) {
          if (f.field_key === 'gene_symbol') f.value = symbol
          if (f.field_key === 'notes') f.value = notes
        }
        return next
      }

      // --- Ordinary Discard when React Query fetchQuery populates v3 before effects run ---
      vi.resetAllMocks()
      const baseB = buildBase('ordinary-discard-cache')
      const sidB = baseB.session.session_id
      const rev1 = isEnvelope ? baseB.candidates[0].projection_ref!.envelope_revision : 1
      const bV1 = withRev(baseB, rev1, 'APOE')
      const bV2 = withRev(baseB, rev1 + 1, 'REMOTE_V2')
      const bV3 = withRev(baseB, rev1 + 2, 'REMOTE_V3')
      const qcB = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKeyB = ['curation-workspace', sidB] as const
      qcB.setQueryData(wsKeyB, structuredClone(bV1))
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(bV2))

      const mB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcB, wsKeyB, bV1) },
      )
      act(() => {
        mB.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_B' })
      })
      await act(async () => {
        expect(await mB.result.current.autosave.flush()).toBe(false)
      })
      expect(mB.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        serverValue: 'REMOTE_V2',
        needsRefresh: false,
      })

      await act(async () => {
        await qcB.fetchQuery({
          queryKey: wsKeyB,
          queryFn: async () => structuredClone(bV3),
        })
        expect(
          await mB.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol'),
        ).toBe(true)
      })
      expect(
        qcB
          .getQueryData<CurationWorkspace>(wsKeyB)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('REMOTE_V3')
      expect(mB.result.current.autosave.hasConflicts).toBe(false)
      mB.unmount()

      // --- Unmount before queued ordinary Discard runs (sibling save fails offline) ---
      vi.resetAllMocks()
      const baseC = buildBase('unmount-ordinary-discard')
      const sidC = baseC.session.session_id
      const cV1 = withRev(baseC, rev1, 'APOE', 'notes1')
      const cV2 = withRev(baseC, rev1 + 1, 'REMOTE_V2', 'notes1')
      const qcC = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKeyC = ['curation-workspace', sidC] as const
      qcC.setQueryData(wsKeyC, structuredClone(cV1))
      const delayedSiblingFail = createDeferred<never>()
      let callsC = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          callsC += 1
          if (callsC === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          callsC += 1
          if (callsC === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(cV2))

      const mC1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcC, wsKeyC, cV1) },
      )
      act(() => {
        mC1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_C' })
      })
      await act(async () => {
        expect(await mC1.result.current.autosave.flush()).toBe(false)
      })
      act(() => {
        mC1.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NOTES_LOCAL' })
      })
      let siblingFlush: Promise<boolean>
      let queuedDiscard: Promise<boolean>
      act(() => {
        siblingFlush = mC1.result.current.autosave.flush()
        queuedDiscard = mC1.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(callsC).toBe(2)
      })
      mC1.unmount()

      await act(async () => {
        delayedSiblingFail.reject(new Error('offline'))
        expect(await siblingFlush!).toBe(false)
        expect(await queuedDiscard!).toBe(true)
      })

      const mC2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qcC, wsKeyC, cV2) },
      )
      expect(
        mC2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('REMOTE_V2')
      expect(
        mC2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'notes',
        )?.value,
      ).toBe('NOTES_LOCAL')
      expect(mC2.result.current.autosave.hasConflicts).toBe(false)
      expect(mC2.result.current.autosave.warning).toMatch(/Autosave could not/)
      mC2.unmount()
      await act(async () => {
        await Promise.resolve()
      })
    }
  })

  it('prevents delayed sibling saves from regressing conflicts before Discard and binds queued Keep/Discard to invocation editSeq (draft & envelope)', async () => {
    const makeCachedWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      fallbackWs: CurationWorkspace,
    ) =>
      function CachedWrapper({ children }: { children: ReactNode }) {
        const [ws, setWs] = useState<CurationWorkspace>(
          () => qc.getQueryData<CurationWorkspace>(wsKey) ?? structuredClone(fallbackWs),
        )
        const setWorkspaceSynced = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            setWs((cur) => {
              const resolved = typeof next === 'function' ? next(cur) : next
              qc.setQueryData(wsKey, resolved)
              return resolved
            })
          },
          [],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace: setWorkspaceSynced,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspaceSynced, ws],
        )
        return (
          <QueryClientProvider client={qc}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }

    for (const mode of ['draft', 'envelope'] as const) {
      const isEnvelope = mode === 'envelope'
      const buildBase = (suffix: string) => {
        const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r21-${mode}-${suffix}`
        raw.session.session_id = sid
        raw.candidates[0].session_id = sid
        return raw
      }
      const withRev = (ws: CurationWorkspace, version: number, symbol: string, notes = 'init'): CurationWorkspace => {
        const next = structuredClone(ws)
        next.candidates[0].draft.version = version
        if (next.candidates[0].projection_ref) {
          next.candidates[0].projection_ref.envelope_revision = version
        }
        for (const f of next.candidates[0].draft.fields) {
          if (f.field_key === 'gene_symbol') f.value = symbol
          if (f.field_key === 'notes') f.value = notes
        }
        return next
      }

      // --- Part 1: Delayed sibling save (v3) after external v4 (both state-updated and pre-effect cache orderings) ---
      for (const ordering of ['after-effect', 'before-effect'] as const) {
        vi.resetAllMocks()
        const base = buildBase(`delayed-sibling-${ordering}`)
        const sid = base.session.session_id
        const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
        const v1 = withRev(base, rev1, 'APOE', 'n1')
        const v2 = withRev(base, rev1 + 1, 'REMOTE_V2', 'n1')
        const v3Sibling = withRev(base, rev1 + 2, 'REMOTE_V2', 'NOTES_V3')
        const v4External = withRev(base, rev1 + 3, 'REMOTE_V4', 'NOTES_V3')

        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const wsKey = ['curation-workspace', sid] as const
        qc.setQueryData(wsKey, structuredClone(v1))

        const delayedSiblingEnv = createDeferred<
          Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
            action_log_entry: CurationWorkspace['action_log'][0] | null
          }
        >()
        const delayedSiblingDraft = createDeferred<{
          candidate: CurationWorkspace['candidates'][0]
          draft: CurationWorkspace['candidates'][0]['draft']
          action_log_entry: CurationWorkspace['action_log'][0] | null
        }>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedSiblingEnv.promise
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedSiblingDraft.promise
          })
        }
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))

        const m = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: makeCachedWrapper(qc, wsKey, v1) },
        )
        act(() => {
          m.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
        })
        await act(async () => {
          expect(await m.result.current.autosave.flush()).toBe(false)
        })
        act(() => {
          m.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NOTES_V3' })
        })
        let siblingFlush: Promise<boolean>
        act(() => {
          siblingFlush = m.result.current.autosave.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(2)
        })

        // External v4 arrives either into React state OR into React Query cache pre-effect.
        if (ordering === 'after-effect') {
          act(() => {
            m.result.current.context.setWorkspace(structuredClone(v4External))
          })
        } else {
          await act(async () => {
            await qc.fetchQuery({
              queryKey: wsKey,
              queryFn: async () => structuredClone(v4External),
            })
          })
        }

        // Delayed sibling v3 response now settles -> MUST NOT regress version or conflict!
        await act(async () => {
          if (isEnvelope) {
            delayedSiblingEnv.resolve(
              buildEnvelopePatchResponse({
                workspace: v2,
                fieldKey: 'notes',
                fieldPath: 'notes',
                value: 'NOTES_V3',
                before: 'n1',
                previousRevision: rev1 + 1,
                envelopeRevision: rev1 + 2,
              }),
            )
          } else {
            delayedSiblingDraft.resolve({
              candidate: v3Sibling.candidates[0],
              draft: v3Sibling.candidates[0].draft,
              action_log_entry: null,
            })
          }
          await siblingFlush!
        })

        // Discard A -> MUST restore REMOTE_V4, NEVER retain MINE!
        await act(async () => {
          expect(
            await m.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol'),
          ).toBe(true)
        })
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
        ).toBe('REMOTE_V4')
        expect(m.result.current.autosave.hasConflicts).toBe(false)
        m.unmount()
      }

      // --- Part 2: Queued Keep (with override) & Discard behind in-flight sibling save reject when newer same-field edit arrives ---
      for (const action of ['keep', 'discard'] as const) {
        vi.resetAllMocks()
        const base = buildBase(`queued-${action}-newer-edit`)
        const sid = base.session.session_id
        const rev1 = isEnvelope ? base.candidates[0].projection_ref!.envelope_revision : 1
        const v1 = withRev(base, rev1, 'APOE', 'n1')
        const v2 = withRev(base, rev1 + 1, 'REMOTE_V2', 'n1')
        const v3Sibling = withRev(base, rev1 + 2, 'REMOTE_V2', 'NOTES_V3')
        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const wsKey = ['curation-workspace', sid] as const
        qc.setQueryData(wsKey, structuredClone(v1))

        const delayedSiblingEnv = createDeferred<
          Omit<ReturnType<typeof buildEnvelopePatchResponse>, 'action_log_entry'> & {
            action_log_entry: CurationWorkspace['action_log'][0] | null
          }
        >()
        const delayedSiblingDraft = createDeferred<{
          candidate: CurationWorkspace['candidates'][0]
          draft: CurationWorkspace['candidates'][0]['draft']
          action_log_entry: CurationWorkspace['action_log'][0] | null
        }>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedSiblingEnv.promise
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) throw { status: 409 }
            return delayedSiblingDraft.promise
          })
        }
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))

        const m = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: makeCachedWrapper(qc, wsKey, v1) },
        )
        act(() => {
          m.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_V1' })
        })
        await act(async () => {
          expect(await m.result.current.autosave.flush()).toBe(false)
        })
        act(() => {
          m.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NOTES_V3' })
        })
        let siblingFlush: Promise<boolean>
        let queuedDecision: Promise<boolean>
        act(() => {
          siblingFlush = m.result.current.autosave.flush()
          queuedDecision =
            action === 'keep'
              ? m.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol', {
                  field_key: 'gene_symbol',
                  value: 'OVERRIDE_OLD',
                })
              : m.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
        })
        await waitFor(() => {
          expect(calls).toBe(2)
        })
        // Queue a newer local edit on the SAME conflicted field while Keep/Discard waits!
        act(() => {
          m.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_V2' })
        })

        await act(async () => {
          if (isEnvelope) {
            delayedSiblingEnv.resolve(
              buildEnvelopePatchResponse({
                workspace: v2,
                fieldKey: 'notes',
                fieldPath: 'notes',
                value: 'NOTES_V3',
                before: 'n1',
                previousRevision: rev1 + 1,
                envelopeRevision: rev1 + 2,
              }),
            )
          } else {
            delayedSiblingDraft.resolve({
              candidate: v3Sibling.candidates[0],
              draft: v3Sibling.candidates[0].draft,
              action_log_entry: null,
            })
          }
          await siblingFlush!
          expect(await queuedDecision!).toBe(false)
        })

        expect(m.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
          localValue: 'MINE_V2',
          serverValue: 'REMOTE_V2',
        })
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('MINE_V2')
        expect(calls).toBe(2)
        m.unmount()
      }
    }
  })

  it('reapplies held local value on failed 409 refresh after external replacement and binds queued Retry refresh to invocation editSeq (draft & envelope)', async () => {
    const makeCachedWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      fallbackWs: CurationWorkspace,
    ) =>
      function CachedWrapper({ children }: { children: ReactNode }) {
        const [ws, setWs] = useState<CurationWorkspace>(
          () => qc.getQueryData<CurationWorkspace>(wsKey) ?? structuredClone(fallbackWs),
        )
        const setWorkspaceSynced = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            setWs((cur) => {
              const resolved = typeof next === 'function' ? next(cur) : next
              qc.setQueryData(wsKey, resolved)
              return resolved
            })
          },
          [],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace: setWorkspaceSynced,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspaceSynced, ws],
        )
        return (
          <QueryClientProvider client={qc}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }

    for (const mode of ['draft', 'envelope'] as const) {
      const isEnvelope = mode === 'envelope'
      const buildBase = (suffix: string) => {
        const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r22-${mode}-${suffix}`
        raw.session.session_id = sid
        raw.candidates[0].session_id = sid
        return raw
      }
      const withRev = (ws: CurationWorkspace, version: number, symbol: string, notes = 'n1'): CurationWorkspace => {
        const next = structuredClone(ws)
        next.candidates[0].draft.version = version
        if (next.candidates[0].projection_ref) {
          next.candidates[0].projection_ref.envelope_revision = version
        }
        for (const f of next.candidates[0].draft.fields) {
          if (f.field_key === 'gene_symbol') f.value = symbol
          if (f.field_key === 'notes') f.value = notes
        }
        return next
      }

      // --- Part 1: External replacement while save is in flight + 409 + failed refresh keeps held local value displayed ---
      vi.resetAllMocks()
      const base1 = buildBase('failed-refresh-external-replace')
      const sid1 = base1.session.session_id
      const rev1 = isEnvelope ? base1.candidates[0].projection_ref!.envelope_revision : 1
      const v1 = withRev(base1, rev1, 'APOE')
      const v2External = withRev(base1, rev1 + 1, 'REMOTE_V2')
      const qc1 = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey1 = ['curation-workspace', sid1] as const
      qc1.setQueryData(wsKey1, structuredClone(v1))
      const inFlight409 = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => inFlight409.promise)
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => inFlight409.promise)
      }
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc1, wsKey1, v1) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
      })
      let flush1: Promise<boolean>
      act(() => {
        flush1 = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(
          isEnvelope
            ? serviceMocks.patchCurationEnvelopeField
            : serviceMocks.autosaveCurationCandidateDraft,
        ).toHaveBeenCalledTimes(1)
      })
      // External v2 replaces the workspace while save is in flight, then save 409s and refresh fails.
      act(() => {
        m1.result.current.context.setWorkspace(structuredClone(v2External))
      })
      await act(async () => {
        inFlight409.reject({ status: 409 })
        expect(await flush1!).toBe(false)
      })
      expect(m1.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE',
        needsRefresh: true,
      })
      expect(
        m1.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('MINE')
      m1.unmount()

      // --- Part 2: Queued Retry refresh behind failing sibling save rejects obsolete override when newer local edit arrives ---
      vi.resetAllMocks()
      const base2 = buildBase('queued-retry-newer-edit')
      const sid2 = base2.session.session_id
      const bV1 = withRev(base2, rev1, 'APOE', 'n1')
      const bV2Unchanged = withRev(base2, rev1 + 1, 'APOE', 'n2')
      const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey2 = ['curation-workspace', sid2] as const
      qc2.setQueryData(wsKey2, structuredClone(bV1))
      const delayedSiblingFail = createDeferred<never>()
      let calls2 = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls2 += 1
          if (calls2 === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls2 += 1
          if (calls2 === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(structuredClone(bV2Unchanged))

      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc2, wsKey2, bV1) },
      )
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_V1' })
      })
      await act(async () => {
        expect(await m2.result.current.autosave.flush()).toBe(false)
      })
      expect(m2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')?.needsRefresh).toBe(true)

      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NOTES_LOCAL' })
      })
      let sibFlush: Promise<boolean>
      let queuedRetry: Promise<boolean>
      act(() => {
        sibFlush = m2.result.current.autosave.flush()
        queuedRetry = m2.result.current.autosave.refreshFieldConflict('candidate-1', 'gene_symbol', {
          field_key: 'gene_symbol',
          value: 'STALE_OVERRIDE',
        })
      })
      await waitFor(() => {
        expect(calls2).toBe(2)
      })
      // Queue a newer local edit while Retry refresh is waiting in saveSequenceRef.
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_V2' })
      })
      await act(async () => {
        delayedSiblingFail.reject(new Error('offline'))
        expect(await sibFlush!).toBe(false)
        expect(await queuedRetry!).toBe(false)
      })
      expect(m2.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE_V2',
        needsRefresh: true,
      })
      expect(
        m2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('MINE_V2')
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      expect(calls2).toBe(isEnvelope ? 2 : 3)
      m2.unmount()
    }
  })

  it('preserves failure warnings across live handoffs and buffers unmounted envelope 422 rejections even when refresh fails', async () => {
    const makeCachedWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      fallbackWs: CurationWorkspace,
    ) =>
      function CachedWrapper({ children }: { children: ReactNode }) {
        const [ws, setWs] = useState<CurationWorkspace>(
          () => qc.getQueryData<CurationWorkspace>(wsKey) ?? structuredClone(fallbackWs),
        )
        const setWorkspaceSynced = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            setWs((cur) => {
              const resolved = typeof next === 'function' ? next(cur) : next
              qc.setQueryData(wsKey, resolved)
              return resolved
            })
          },
          [],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace: setWorkspaceSynced,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspaceSynced, ws],
        )
        return (
          <QueryClientProvider client={qc}>
            <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          </QueryClientProvider>
        )
      }

    // --- Part A: Live offline sibling failure delivered to remounted editor before queued Discard resolves ---
    for (const mode of ['draft', 'envelope'] as const) {
      vi.resetAllMocks()
      const isEnvelope = mode === 'envelope'
      const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const sid = `session-r22-live-offline-${mode}`
      raw.session.session_id = sid
      raw.candidates[0].session_id = sid
      const rev1 = isEnvelope ? raw.candidates[0].projection_ref!.envelope_revision : 1
      const v1 = structuredClone(raw)
      const v2 = structuredClone(raw)
      v2.candidates[0].draft.version = rev1 + 1
      if (v2.candidates[0].projection_ref) v2.candidates[0].projection_ref.envelope_revision = rev1 + 1
      v2.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'REMOTE_V2'

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(v1))
      const delayedSiblingFail = createDeferred<never>()
      let calls = 0
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
          calls += 1
          if (calls === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
          calls += 1
          if (calls === 1) throw { status: 409 }
          return delayedSiblingFail.promise
        })
      }
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(v2))

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc, wsKey, v1) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_A' })
      })
      await act(async () => {
        expect(await m1.result.current.autosave.flush()).toBe(false)
      })
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'NOTES_LOCAL' })
      })
      let siblingFlush: Promise<boolean>
      let queuedDiscard: Promise<boolean>
      act(() => {
        siblingFlush = m1.result.current.autosave.flush()
        queuedDiscard = m1.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(calls).toBe(2)
      })
      m1.unmount()

      // Mount 2 mounts BEFORE the offline sibling failure settles!
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc, wsKey, v2) },
      )
      await act(async () => {
        delayedSiblingFail.reject(new Error('offline'))
        expect(await siblingFlush!).toBe(false)
        expect(await queuedDiscard!).toBe(true)
      })
      expect(m2.result.current.autosave.hasConflicts).toBe(false)
      expect(m2.result.current.autosave.warning).toMatch(/Autosave could not/)
      expect(
        m2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('REMOTE_V2')
      m2.unmount()
      await act(async () => {
        await Promise.resolve()
      })
    }

    // --- Part B: Envelope 422 before remount (both successful and failed refresh) preserves warning, wasFieldRejected, and reverts rejected value ---
    for (const refreshOutcome of ['succeeds', 'fails'] as const) {
      vi.resetAllMocks()
      const raw = withNotesField(buildEnvelopeWorkspace({}))
      const sid = `session-r22-env-422-${refreshOutcome}`
      raw.session.session_id = sid
      raw.candidates[0].session_id = sid
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(raw))

      const delayed422 = createDeferred<never>()
      serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => delayed422.promise)
      if (refreshOutcome === 'succeeds') {
        serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(structuredClone(raw))
      } else {
        serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))
      }

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc, wsKey, raw) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'INVALID_VAL' })
      })
      let flushPromise: Promise<boolean>
      act(() => {
        flushPromise = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
      })
      m1.unmount()

      // 422 arrives while NO editor is mounted!
      await act(async () => {
        delayed422.reject(Object.assign(new Error('Conformance rule rejected value'), { status: 422 }))
        expect(await flushPromise!).toBe(false)
      })

      // Mount 2 remounts with cached workspace -> MUST revert INVALID_VAL to BRCA1, mark rejected, and show warning!
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeCachedWrapper(qc, wsKey, raw) },
      )
      expect(m2.result.current.autosave.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(true)
      expect(m2.result.current.autosave.warning).toContain('Conformance rule rejected value')
      expect(
        m2.result.current.context.workspace.candidates[0].draft.fields.find(
          (f) => f.field_key === 'gene_symbol',
        )?.value,
      ).toBe('BRCA1')
      m2.unmount()
    }
  })

  it('prevents structural-sharing self-reconciliation on failed 409 refresh, reverts partial-queue 422 at request revision, and buffers mid-refresh unmount rejections', async () => {
    const makeSubscribedRQWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      initialWs: CurationWorkspace,
    ) => {
      function InnerProvider({ children }: { children: ReactNode }) {
        const { data } = useQuery<CurationWorkspace>({
          queryKey: wsKey,
          queryFn: async () => initialWs,
          initialData: initialWs,
          staleTime: Infinity,
        })
        const ws = data ?? initialWs
        const setWorkspace = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
              const base = cur ?? ws
              return typeof next === 'function' ? next(base) : next
            })
          },
          [ws],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId: 'candidate-1',
            activeCandidate: ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspace, ws],
        )
        return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
      }
      return function SubscribedRQWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc}>
            <InnerProvider>{children}</InnerProvider>
          </QueryClientProvider>
        )
      }
    }

    // --- Part 1: Subscribed useQuery (default structuralSharing: true) + failed 409 refresh after external replacement ---
    for (const mode of ['draft', 'envelope'] as const) {
      vi.resetAllMocks()
      const isEnvelope = mode === 'envelope'
      const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
      const sid = `session-r23-struct-share-${mode}`
      raw.session.session_id = sid
      raw.candidates[0].session_id = sid
      const rev1 = isEnvelope ? raw.candidates[0].projection_ref!.envelope_revision : 1
      const v1 = structuredClone(raw)
      const v2Remote = structuredClone(raw)
      v2Remote.candidates[0].draft.version = rev1 + 1
      if (v2Remote.candidates[0].projection_ref) {
        v2Remote.candidates[0].projection_ref.envelope_revision = rev1 + 1
      }
      v2Remote.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'REMOTE_V2'

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(v1))
      const inFlight409 = createDeferred<never>()
      if (isEnvelope) {
        serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => inFlight409.promise)
      } else {
        serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => inFlight409.promise)
      }
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValueOnce(structuredClone(v2Remote))

      const m = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, v1) },
      )
      act(() => {
        m.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
      })
      let flushPromise: Promise<boolean>
      act(() => {
        flushPromise = m.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(
          isEnvelope
            ? serviceMocks.patchCurationEnvelopeField
            : serviceMocks.autosaveCurationCandidateDraft,
        ).toHaveBeenCalledTimes(1)
      })
      // External replacement arrives in subscribed React Query cache while save is in flight.
      act(() => {
        qc.setQueryData(wsKey, structuredClone(v2Remote))
      })
      await waitFor(() => {
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('REMOTE_V2')
      })
      await act(async () => {
        inFlight409.reject({ status: 409 })
        expect(await flushPromise!).toBe(false)
      })
      // Structural sharing MUST NOT turn optimistic MINE into authoritative serverValue!
      await waitFor(() => {
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('MINE')
      })
      expect(m.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
        localValue: 'MINE',
        needsRefresh: true,
      })
      // Discard triggers authoritative refresh and restores REMOTE_V2 (NEVER leaves MINE!).
      await act(async () => {
        expect(
          await m.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol'),
        ).toBe(true)
      })
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('REMOTE_V2')
      await waitFor(() => {
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('REMOTE_V2')
      })
      expect(m.result.current.autosave.hasConflicts).toBe(false)
      m.unmount()
    }

    // --- Part 2: Partially saved envelope queue (patch 1 succeeds rev -> rev+1, patch 2 gets 422, refresh fails) ---
    {
      vi.resetAllMocks()
      const raw = withNotesField(buildEnvelopeWorkspace({}))
      const sid = 'session-r23-partial-queue-422'
      raw.session.session_id = sid
      raw.candidates[0].session_id = sid
      const rev1 = raw.candidates[0].projection_ref!.envelope_revision
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(raw))

      let callNum = 0
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
        callNum += 1
        if (callNum === 1) {
          return buildEnvelopePatchResponse({
            workspace: raw,
            fieldKey: 'gene_symbol',
            fieldPath: 'gene.symbol',
            value: 'MINE',
            before: 'BRCA1',
            previousRevision: rev1,
            envelopeRevision: rev1 + 1,
          })
        }
        throw Object.assign(new Error('notes rejected'), { status: 422 })
      })
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

      const m = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, raw) },
      )
      act(() => {
        m.result.current.autosave.queueFieldChanges([
          { field_key: 'gene_symbol', value: 'MINE' },
          { field_key: 'notes', value: 'BAD_NOTE' },
        ])
      })
      await act(async () => {
        expect(await m.result.current.autosave.flush()).toBe(false)
      })
      // Patch 1 stays saved at rev+1 ('MINE'), patch 2 is reverted to its pre-edit value (not 'BAD_NOTE')!
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('MINE')
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'notes')?.value,
      ).toBe('Initial note')
      await waitFor(() => {
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('MINE')
        expect(
          m.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'notes',
          )?.value,
        ).toBe('Initial note')
      })
      expect(m.result.current.autosave.wasFieldRejected('candidate-1', 'notes')).toBe(true)
      expect(m.result.current.autosave.warning).toContain('notes rejected')
      m.unmount()
    }

    // --- Part 3: Unmount BETWEEN mounted 422 and failed/succeeded refresh GET buffers rejection for remount ---
    for (const refreshOutcome of ['fails', 'succeeds'] as const) {
      vi.resetAllMocks()
      const raw = withNotesField(buildEnvelopeWorkspace({}))
      const sid = `session-r23-unmount-mid-422-refresh-${refreshOutcome}`
      raw.session.session_id = sid
      raw.candidates[0].session_id = sid
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(raw))

      const delayedGet = createDeferred<CurationWorkspace>()
      serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce(
        Object.assign(new Error('mid-refresh 422'), { status: 422 }),
      )
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => delayedGet.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, raw) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'INVALID_MID' })
      })
      let flushPromise: Promise<boolean>
      act(() => {
        flushPromise = m1.result.current.autosave.flush()
      })
      // Wait until 422 arrived while m1 is still mounted and post-422 GET started!
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      // Unmount m1 WHILE post-422 GET is still in flight!
      m1.unmount()

      await act(async () => {
        if (refreshOutcome === 'fails') {
          delayedGet.reject(new Error('offline'))
        } else {
          delayedGet.resolve(structuredClone(raw))
        }
        expect(await flushPromise!).toBe(false)
      })

      // Remount from React Query cache -> MUST revert INVALID_MID to BRCA1, mark rejected, and show warning!
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, qc.getQueryData<CurationWorkspace>(wsKey)!) },
      )
      expect(m2.result.current.autosave.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(true)
      expect(m2.result.current.autosave.warning).toContain('mid-refresh 422')
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('BRCA1')
      await waitFor(() => {
        expect(
          m2.result.current.context.workspace.candidates[0].draft.fields.find(
            (f) => f.field_key === 'gene_symbol',
          )?.value,
        ).toBe('BRCA1')
      })
      m2.unmount()
    }
  })

  it('preserves optimistic conflict provenance across remount and session_version updates, and reverts predecessor 422 field during concurrent cross-candidate save', async () => {
    const makeSubscribedRQWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      initialWs: CurationWorkspace,
      activeCandidateId = 'candidate-1',
    ) => {
      function InnerProvider({ children }: { children: ReactNode }) {
        const { data } = useQuery<CurationWorkspace>({
          queryKey: wsKey,
          queryFn: async () => initialWs,
          initialData: initialWs,
          staleTime: Infinity,
        })
        const ws = data ?? initialWs
        const setWorkspace = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
              const base = cur ?? ws
              return typeof next === 'function' ? next(base) : next
            })
          },
          [ws],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId,
            activeCandidate:
              ws.candidates.find((c) => c.candidate_id === activeCandidateId) ?? ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspace, ws],
        )
        return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
      }
      return function SubscribedRQWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc}>
            <InnerProvider>{children}</InnerProvider>
          </QueryClientProvider>
        )
      }
    }

    // --- Part 1: Optimistic conflict provenance across remount AND session_version-only updates (draft & envelope) ---
    for (const mode of ['draft', 'envelope'] as const) {
      for (const trigger of ['remount', 'session-version'] as const) {
        vi.resetAllMocks()
        const isEnvelope = mode === 'envelope'
        const raw = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r24-prov-${mode}-${trigger}`
        raw.session.session_id = sid
        raw.candidates[0].session_id = sid
        const rev1 = isEnvelope ? raw.candidates[0].projection_ref!.envelope_revision : 1
        const v1 = structuredClone(raw)
        const v2Remote = structuredClone(raw)
        v2Remote.candidates[0].draft.version = rev1 + 1
        if (v2Remote.candidates[0].projection_ref) {
          v2Remote.candidates[0].projection_ref.envelope_revision = rev1 + 1
        }
        v2Remote.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'REMOTE_V2'

        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const wsKey = ['curation-workspace', sid] as const
        qc.setQueryData(wsKey, structuredClone(v1))
        const inFlight409 = createDeferred<never>()
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => inFlight409.promise)
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => inFlight409.promise)
        }
        serviceMocks.fetchCurationWorkspace
          .mockRejectedValueOnce(new Error('offline'))
          .mockResolvedValueOnce(structuredClone(v2Remote))

        const m1 = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: makeSubscribedRQWrapper(qc, wsKey, v1) },
        )
        act(() => {
          m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
        })
        let flushPromise: Promise<boolean>
        act(() => {
          flushPromise = m1.result.current.autosave.flush()
        })
        await waitFor(() => {
          expect(
            isEnvelope
              ? serviceMocks.patchCurationEnvelopeField
              : serviceMocks.autosaveCurationCandidateDraft,
          ).toHaveBeenCalledTimes(1)
        })
        act(() => {
          qc.setQueryData(wsKey, structuredClone(v2Remote))
        })
        await waitFor(() => {
          expect(
            m1.result.current.context.workspace.candidates[0].draft.fields.find(
              (f) => f.field_key === 'gene_symbol',
            )?.value,
          ).toBe('REMOTE_V2')
        })
        await act(async () => {
          inFlight409.reject({ status: 409 })
          expect(await flushPromise!).toBe(false)
        })
        await waitFor(() => {
          expect(
            m1.result.current.context.workspace.candidates[0].draft.fields.find(
              (f) => f.field_key === 'gene_symbol',
            )?.value,
          ).toBe('MINE')
        })

        let activeHook = m1
        if (trigger === 'remount') {
          m1.unmount()
          activeHook = renderHook(
            () => ({
              autosave: useAutosave({ debounceMs: 60_000 }),
              context: useCurationWorkspaceContext(),
            }),
            { wrapper: makeSubscribedRQWrapper(qc, wsKey, qc.getQueryData<CurationWorkspace>(wsKey)!) },
          )
        } else {
          act(() => {
            qc.setQueryData<CurationWorkspace>(wsKey, (cur) => ({
              ...cur!,
              session: {
                ...cur!.session,
                session_version: (cur!.session.session_version ?? 1) + 1,
              },
            }))
          })
          await waitFor(() => {
            expect(activeHook.result.current.context.workspace.session.session_version).toBe(
              (v1.session.session_version ?? 1) + 1,
            )
          })
        }

        // Must STILL require refresh — optimistic MINE must NEVER become authoritative serverValue!
        expect(
          activeHook.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol'),
        ).toMatchObject({
          localValue: 'MINE',
          needsRefresh: true,
        })
        await act(async () => {
          expect(
            await activeHook.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol'),
          ).toBe(true)
        })
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
        ).toBe('REMOTE_V2')
        await waitFor(() => {
          expect(
            activeHook.result.current.context.workspace.candidates[0].draft.fields.find(
              (f) => f.field_key === 'gene_symbol',
            )?.value,
          ).toBe('REMOTE_V2')
        })
        activeHook.unmount()
      }
    }

    // --- Part 2: Successful predecessor 422 refresh on Candidate A restores A even while Candidate B saves concurrently ---
    {
      vi.resetAllMocks()
      const base = withNotesField(buildEnvelopeWorkspace({}))
      const sid = 'session-r24-cross-candidate-422'
      base.session.session_id = sid
      const candA = structuredClone(base.candidates[0])
      candA.session_id = sid
      const candB = structuredClone(base.candidates[0])
      candB.candidate_id = 'candidate-2'
      candB.session_id = sid
      candB.display_label = 'Candidate 2'
      candB.order = 1
      candB.draft.draft_id = 'draft-2'
      candB.draft.candidate_id = 'candidate-2'
      candB.projection_ref = {
        envelope_id: 'envelope-2',
        object_id: 'object-2',
        envelope_revision: 7,
      }
      const wsInitial: CurationWorkspace = {
        ...base,
        candidates: [candA, candB],
      }

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(wsInitial))

      const delayed422Get = createDeferred<CurationWorkspace>()
      const delayedSaveB = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      let patchCall = 0
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
        patchCall += 1
        if (patchCall === 1) {
          throw Object.assign(new Error('Candidate A rejected'), { status: 422 })
        }
        return delayedSaveB.promise
      })
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => delayed422Get.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, wsInitial, 'candidate-1') },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_A' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      // Unmount while A's post-422 GET is in flight, then remount on Candidate B.
      m1.unmount()

      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        {
          wrapper: makeSubscribedRQWrapper(
            qc,
            wsKey,
            qc.getQueryData<CurationWorkspace>(wsKey)!,
            'candidate-2',
          ),
        },
      )
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = m2.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(patchCall).toBe(2)
      })

      // Candidate A's post-422 GET succeeds while Candidate B's save is in flight!
      await act(async () => {
        delayed422Get.resolve(structuredClone(wsInitial))
        expect(await flushA!).toBe(false)
      })

      // Now Candidate B's save completes, advancing envelope-2 to revision 8!
      const wsBOnly = { ...wsInitial, candidates: [candB] }
      await act(async () => {
        delayedSaveB.resolve(
          buildEnvelopePatchResponse({
            workspace: wsBOnly,
            fieldKey: 'gene_symbol',
            fieldPath: 'gene.symbol',
            value: 'SAVED_B',
            before: 'BRCA1',
            previousRevision: 7,
            envelopeRevision: 8,
          }),
        )
        // flushB accounts for predecessor flushA's 422 rejection (returning false), while
        // saving Candidate B cleanly; subsequent flush() returns true with zero pending edits.
        expect(await flushB!).toBe(false)
        expect(await m2.result.current.autosave.flush()).toBe(true)
      })

      // Candidate A MUST be reverted to BRCA1, Candidate B MUST retain SAVED_B, and rejection warning stays intact!
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates.find((c) => c.candidate_id === 'candidate-1')
          ?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('BRCA1')
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates.find((c) => c.candidate_id === 'candidate-2')
          ?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
      ).toBe('SAVED_B')
      expect(m2.result.current.autosave.wasFieldRejected('candidate-1', 'gene_symbol')).toBe(true)
      expect(m2.result.current.autosave.hasPendingEdits).toBe(false)
      expect(m2.result.current.autosave.warning).toContain('Candidate A rejected')
      m2.unmount()
    }
  })

  it('scopes completed-save handoffs to saved candidates and synchronizes advancing Candidate A revision on concurrent 422 refresh', async () => {
    const makeSubscribedRQWrapper = (
      qc: QueryClient,
      wsKey: readonly ['curation-workspace', string],
      initialWs: CurationWorkspace,
      activeCandidateId = 'candidate-1',
    ) => {
      function InnerProvider({ children }: { children: ReactNode }) {
        const { data } = useQuery<CurationWorkspace>({
          queryKey: wsKey,
          queryFn: async () => initialWs,
          initialData: initialWs,
          staleTime: Infinity,
        })
        const ws = data ?? initialWs
        const setWorkspace = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
              const base = cur ?? ws
              return typeof next === 'function' ? next(base) : next
            })
          },
          [ws],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId,
            activeCandidate:
              ws.candidates.find((c) => c.candidate_id === activeCandidateId) ?? ws.candidates[0] ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspace, ws],
        )
        return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
      }
      return function SubscribedRQWrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc}>
            <InnerProvider>{children}</InnerProvider>
          </QueryClientProvider>
        )
      }
    }

    // --- Part 1: Unmounted sibling save on Candidate B MUST NOT clear Candidate A's optimistic conflict provenance ---
    for (const mode of ['draft', 'envelope'] as const) {
      for (const delivery of ['live', 'buffered'] as const) {
        vi.resetAllMocks()
        const isEnvelope = mode === 'envelope'
        const base = withNotesField(isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace())
        const sid = `session-r25-scoped-save-${mode}-${delivery}`
        base.session.session_id = sid
        const candA = structuredClone(base.candidates[0])
        candA.session_id = sid
        const candB = structuredClone(base.candidates[0])
        candB.candidate_id = 'candidate-2'
        candB.session_id = sid
        candB.display_label = 'Candidate 2'
        candB.order = 1
        candB.draft.draft_id = 'draft-2'
        candB.draft.candidate_id = 'candidate-2'
        if (candB.projection_ref) {
          candB.projection_ref = {
            envelope_id: 'envelope-2',
            object_id: 'object-2',
            envelope_revision: 7,
          }
        }
        const rev1 = isEnvelope ? 7 : 1
        const wsV1: CurationWorkspace = { ...base, candidates: [candA, candB] }
        const wsV2A = structuredClone(wsV1)
        wsV2A.candidates[0].draft.version = rev1 + 1
        if (wsV2A.candidates[0].projection_ref) {
          wsV2A.candidates[0].projection_ref.envelope_revision = rev1 + 1
        }
        wsV2A.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'REMOTE_A'

        const wsV2B = structuredClone(wsV2A)
        wsV2B.candidates[1].draft.version = rev1 + 1
        if (wsV2B.candidates[1].projection_ref) {
          wsV2B.candidates[1].projection_ref.envelope_revision = rev1 + 1
        }
        wsV2B.candidates[1].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'SAVED_B'

        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const wsKey = ['curation-workspace', sid] as const
        qc.setQueryData(wsKey, structuredClone(wsV1))

        const inFlight409A = createDeferred<never>()
        const delayedSaveBEnv = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
        const delayedSaveBDraft = createDeferred<{
          candidate: CurationWorkspace['candidates'][0]
          draft: CurationWorkspace['candidates'][0]['draft']
          action_log_entry: null
        }>()
        let calls = 0
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
            calls += 1
            if (calls === 1) return inFlight409A.promise
            return delayedSaveBEnv.promise
          })
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async () => {
            calls += 1
            if (calls === 1) return inFlight409A.promise
            return delayedSaveBDraft.promise
          })
        }
        serviceMocks.fetchCurationWorkspace
          .mockRejectedValueOnce(new Error('offline'))
          .mockResolvedValueOnce(structuredClone(wsV2B))

        const makeDynamicWrapper = () => {
          function Inner({ children }: { children: ReactNode }) {
            const [activeCandidateId, setActiveCandidateId] = useState('candidate-1')
            const { data } = useQuery<CurationWorkspace>({
              queryKey: wsKey,
              queryFn: async () => wsV1,
              initialData: wsV1,
              staleTime: Infinity,
            })
            const ws = data ?? wsV1
            const setWorkspace = useCallback(
              (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
                qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
                  const baseWs = cur ?? ws
                  return typeof next === 'function' ? next(baseWs) : next
                })
              },
              [ws],
            )
            const value = useMemo(
              () => ({
                workspace: ws,
                setWorkspace,
                session: ws.session,
                candidates: ws.candidates,
                activeCandidateId,
                activeCandidate:
                  ws.candidates.find((c) => c.candidate_id === activeCandidateId)
                  ?? ws.candidates[0]
                  ?? null,
                setActiveCandidate: (cid: string | null) => {
                  if (cid) setActiveCandidateId(cid)
                },
              }),
              [activeCandidateId, setWorkspace, ws],
            )
            return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
          }
          return function Wrapper({ children }: { children: ReactNode }) {
            return (
              <QueryClientProvider client={qc}>
                <Inner>{children}</Inner>
              </QueryClientProvider>
            )
          }
        }

        const m1 = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: makeDynamicWrapper() },
        )
        act(() => {
          m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE' })
        })
        let flushA: Promise<boolean>
        act(() => {
          flushA = m1.result.current.autosave.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(1)
        })
        // External v2 arrives on A, then A 409s and its refresh fails -> MINE held with needsRefresh=true.
        act(() => {
          qc.setQueryData(wsKey, structuredClone(wsV2A))
        })
        await waitFor(() => {
          expect(
            m1.result.current.context.workspace.candidates[0].draft.fields.find(
              (f) => f.field_key === 'gene_symbol',
            )?.value,
          ).toBe('REMOTE_A')
        })
        await act(async () => {
          inFlight409A.reject({ status: 409 })
          expect(await flushA!).toBe(false)
        })
        await waitFor(() => {
          expect(
            m1.result.current.context.workspace.candidates[0].draft.fields.find(
              (f) => f.field_key === 'gene_symbol',
            )?.value,
          ).toBe('MINE')
        })

        // Switch to Candidate B, start saving B, and unmount m1 BEFORE B finishes!
        act(() => {
          m1.result.current.context.setActiveCandidate('candidate-2')
        })
        act(() => {
          m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
        })
        let flushB: Promise<boolean>
        act(() => {
          flushB = m1.result.current.autosave.flush()
        })
        await waitFor(() => {
          expect(calls).toBe(2)
        })
        m1.unmount()

        let m2: ReturnType<typeof renderHook<{ autosave: ReturnType<typeof useAutosave>; context: ReturnType<typeof useCurationWorkspaceContext> }, unknown>> | null = null
        if (delivery === 'live') {
          m2 = renderHook(
            () => ({
              autosave: useAutosave({ debounceMs: 60_000 }),
              context: useCurationWorkspaceContext(),
            }),
            {
              wrapper: makeSubscribedRQWrapper(
                qc,
                wsKey,
                qc.getQueryData<CurationWorkspace>(wsKey)!,
                'candidate-1',
              ),
            },
          )
        }

        await act(async () => {
          if (isEnvelope) {
            delayedSaveBEnv.resolve(
              buildEnvelopePatchResponse({
                workspace: { ...wsV1, candidates: [candB] },
                fieldKey: 'gene_symbol',
                fieldPath: 'gene.symbol',
                value: 'SAVED_B',
                before: 'BRCA1',
                previousRevision: rev1,
                envelopeRevision: rev1 + 1,
              }),
            )
          } else {
            delayedSaveBDraft.resolve({
              candidate: wsV2B.candidates[1],
              draft: wsV2B.candidates[1].draft,
              action_log_entry: null,
            })
          }
          await flushB!
        })

        if (delivery === 'buffered') {
          m2 = renderHook(
            () => ({
              autosave: useAutosave({ debounceMs: 60_000 }),
              context: useCurationWorkspaceContext(),
            }),
            {
              wrapper: makeSubscribedRQWrapper(
                qc,
                wsKey,
                qc.getQueryData<CurationWorkspace>(wsKey)!,
                'candidate-1',
              ),
            },
          )
        }

        // Candidate A MUST STILL require refresh (MINE never became serverValue!), while B is saved!
        expect(m2!.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
          localValue: 'MINE',
          needsRefresh: true,
        })
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates.find((c) => c.candidate_id === 'candidate-2')
            ?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
        ).toBe('SAVED_B')

        // Discarding A performs a real refresh GET and restores REMOTE_A!
        await act(async () => {
          expect(
            await m2!.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol'),
          ).toBe(true)
        })
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates.find((c) => c.candidate_id === 'candidate-1')
            ?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
        ).toBe('REMOTE_A')
        m2!.unmount()
      }
    }

    // --- Part 2: Predecessor 422 refresh returning advancing rev 8 ('REMOTE2') on Candidate A during concurrent B save ---
    {
      vi.resetAllMocks()
      const base = withNotesField(buildEnvelopeWorkspace({}))
      const sid = 'session-r25-422-advancing-rev'
      base.session.session_id = sid
      const candA = structuredClone(base.candidates[0])
      candA.session_id = sid
      const candB = structuredClone(base.candidates[0])
      candB.candidate_id = 'candidate-2'
      candB.session_id = sid
      candB.display_label = 'Candidate 2'
      candB.order = 1
      candB.draft.draft_id = 'draft-2'
      candB.draft.candidate_id = 'candidate-2'
      candB.projection_ref = {
        envelope_id: 'envelope-2',
        object_id: 'object-2',
        envelope_revision: 7,
      }
      const wsInitial: CurationWorkspace = { ...base, candidates: [candA, candB] }
      const wsARev8 = structuredClone(wsInitial)
      wsARev8.candidates[0].draft.version = 8
      wsARev8.candidates[0].projection_ref!.envelope_revision = 8
      wsARev8.candidates[0].draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'REMOTE2'

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(wsInitial))

      const delayed422Get = createDeferred<CurationWorkspace>()
      const delayedSaveB = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      const patchRequests: Array<{ envelope_id: string; expected_revision: number; before: unknown; value: unknown }> = []
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
        patchRequests.push({
          envelope_id: req.envelope_id,
          expected_revision: req.expected_revision,
          before: req.before,
          value: req.value,
        })
        if (patchRequests.length === 1) {
          throw Object.assign(new Error('Candidate A rejected'), { status: 422 })
        }
        if (patchRequests.length === 2) {
          return delayedSaveB.promise
        }
        return buildEnvelopePatchResponse({
          workspace: { ...wsARev8, candidates: [wsARev8.candidates[0]] },
          fieldKey: 'gene_symbol',
          fieldPath: 'gene.symbol',
          value: 'EDITED_A',
          before: 'REMOTE2',
          previousRevision: 8,
          envelopeRevision: 9,
        })
      })
      serviceMocks.fetchCurationWorkspace.mockImplementationOnce(() => delayed422Get.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, wsInitial, 'candidate-1') },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_A' })
      })
      let flushA: Promise<boolean>
      act(() => {
        flushA = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
      })
      m1.unmount()

      // Remount on Candidate B, start saving B.
      const makeSwitchableWrapper = () => {
        function Inner({ children }: { children: ReactNode }) {
          const [activeCandidateId, setActiveCandidateId] = useState('candidate-2')
          const { data } = useQuery<CurationWorkspace>({
            queryKey: wsKey,
            queryFn: async () => wsInitial,
            initialData: wsInitial,
            staleTime: Infinity,
          })
          const ws = data ?? wsInitial
          const setWorkspace = useCallback(
            (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
              qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
                const baseWs = cur ?? ws
                return typeof next === 'function' ? next(baseWs) : next
              })
            },
            [ws],
          )
          const value = useMemo(
            () => ({
              workspace: ws,
              setWorkspace,
              session: ws.session,
              candidates: ws.candidates,
              activeCandidateId,
              activeCandidate:
                ws.candidates.find((c) => c.candidate_id === activeCandidateId)
                ?? ws.candidates[0]
                ?? null,
              setActiveCandidate: (cid: string | null) => {
                if (cid) setActiveCandidateId(cid)
              },
            }),
            [activeCandidateId, setWorkspace, ws],
          )
          return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
        }
        return function Wrapper({ children }: { children: ReactNode }) {
          return (
            <QueryClientProvider client={qc}>
              <Inner>{children}</Inner>
            </QueryClientProvider>
          )
        }
      }

      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSwitchableWrapper() },
      )
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = m2.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(patchRequests.length).toBe(2)
      })

      // Candidate A's post-422 GET returns rev 8 with REMOTE2 while B is in flight!
      await act(async () => {
        delayed422Get.resolve(structuredClone(wsARev8))
        expect(await flushA!).toBe(false)
      })
      // Candidate B finishes saving rev 7 -> 8!
      await act(async () => {
        delayedSaveB.resolve(
          buildEnvelopePatchResponse({
            workspace: { ...wsInitial, candidates: [candB] },
            fieldKey: 'gene_symbol',
            fieldPath: 'gene.symbol',
            value: 'SAVED_B',
            before: 'BRCA1',
            previousRevision: 7,
            envelopeRevision: 8,
          }),
        )
        await flushB!
      })

      // Candidate A MUST now be synchronized at rev 8 with REMOTE2!
      await waitFor(() => {
        const a = m2.result.current.context.workspace.candidates.find((c) => c.candidate_id === 'candidate-1')
        expect(a?.projection_ref?.envelope_revision).toBe(8)
        expect(a?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value).toBe('REMOTE2')
      })

      // Return to Candidate A, edit REMOTE2 -> EDITED_A, and flush -> MUST send expected_revision=8, before='REMOTE2'!
      act(() => {
        m2.result.current.context.setActiveCandidate('candidate-1')
      })
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'EDITED_A' })
      })
      await act(async () => {
        expect(await m2.result.current.autosave.flush()).toBe(true)
      })
      expect(patchRequests[2]).toEqual({
        envelope_id: 'envelope-1',
        expected_revision: 8,
        before: 'REMOTE2',
        value: 'EDITED_A',
      })
      m2.unmount()
    }
  })

  describe('Round 26 predecessor 422 reconciliation and scoped mount-replay warnings', () => {
    const makeSubscribedRQWrapper = (
      qc: QueryClient,
      wsKey: readonly [string, string],
      initialWs: CurationWorkspace,
      activeCandidateId: string,
    ) => {
      function Inner({ children }: { children: ReactNode }) {
        const { data } = useQuery<CurationWorkspace>({
          queryKey: wsKey,
          queryFn: async () => initialWs,
          initialData: initialWs,
          staleTime: Infinity,
        })
        const ws = data ?? initialWs
        const setWorkspace = useCallback(
          (next: CurationWorkspace | ((cur: CurationWorkspace) => CurationWorkspace)) => {
            qc.setQueryData<CurationWorkspace>(wsKey, (cur) => {
              const baseWs = cur ?? ws
              return typeof next === 'function' ? next(baseWs) : next
            })
          },
          [ws],
        )
        const value = useMemo(
          () => ({
            workspace: ws,
            setWorkspace,
            session: ws.session,
            candidates: ws.candidates,
            activeCandidateId,
            activeCandidate:
              ws.candidates.find((c) => c.candidate_id === activeCandidateId)
              ?? ws.candidates[0]
              ?? null,
            setActiveCandidate: vi.fn(),
          }),
          [setWorkspace, ws],
        )
        return <CurationWorkspaceProvider value={value}>{children}</CurationWorkspaceProvider>
      }
      return function Wrapper({ children }: { children: ReactNode }) {
        return (
          <QueryClientProvider client={qc}>
            <Inner>{children}</Inner>
          </QueryClientProvider>
        )
      }
    }

    const buildTwoCandEnvelopeWs = (sid: string) => {
      const base = withNotesField(buildEnvelopeWorkspace({}))
      base.session.session_id = sid
      const candA = structuredClone(base.candidates[0])
      candA.session_id = sid
      const candB = structuredClone(base.candidates[0])
      candB.candidate_id = 'candidate-2'
      candB.session_id = sid
      candB.display_label = 'Candidate 2'
      candB.order = 1
      candB.draft.draft_id = 'draft-2'
      candB.draft.candidate_id = 'candidate-2'
      candB.projection_ref = {
        envelope_id: 'envelope-2',
        object_id: 'object-2',
        envelope_revision: 7,
      }
      return { ...base, candidates: [candA, candB] }
    }

    it('updates existing conflict serverValue on predecessor 422 refresh during concurrent sibling save', async () => {
      vi.resetAllMocks()
      const sid = 'session-r26-422-updates-conflict'
      const wsRev7 = buildTwoCandEnvelopeWs(sid)
      const wsARev8 = structuredClone(wsRev7)
      wsARev8.candidates[0].draft.version = 8
      wsARev8.candidates[0].projection_ref!.envelope_revision = 8
      wsARev8.candidates[0].draft.fields.find((f) => f.field_key === 'notes')!.value = 'notes2'

      const wsARev9 = structuredClone(wsRev7)
      wsARev9.candidates[0].draft.version = 9
      wsARev9.candidates[0].projection_ref!.envelope_revision = 9
      wsARev9.candidates[0].draft.fields.find((f) => f.field_key === 'notes')!.value = 'notes3'

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(wsRev7))

      const delayed422Get = createDeferred<CurationWorkspace>()
      let patchCall = 0
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async () => {
        patchCall += 1
        if (patchCall === 1) throw { status: 409 } // notes conflict on A -> refreshes to rev 8 (notes2)
        if (patchCall === 2) throw Object.assign(new Error('invalid gene'), { status: 422 }) // gene_symbol rejected on A
        // Candidate B saves rev 7 -> 8 so full GET wsARev9 (B@7) would regress B
        return buildEnvelopePatchResponse({
          workspace: { ...wsRev7, candidates: [wsRev7.candidates[1]] },
          fieldKey: 'gene_symbol',
          fieldPath: 'gene.symbol',
          value: 'SAVED_B',
          before: 'BRCA1',
          previousRevision: 7,
          envelopeRevision: 8,
        })
      })
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(structuredClone(wsARev8))
        .mockImplementationOnce(() => delayed422Get.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, wsRev7, 'candidate-1') },
      )
      // Step 1: Create decision-ready conflict on Candidate A `notes` at rev 8 (serverValue: 'notes2').
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'MY_NOTES' })
      })
      await act(async () => {
        expect(await m1.result.current.autosave.flush()).toBe(false)
      })
      const conflictBefore = m1.result.current.autosave.getFieldConflict('candidate-1', 'notes')
      expect(conflictBefore).toMatchObject({
        localValue: 'MY_NOTES',
        serverValue: 'notes2',
        needsRefresh: false,
      })

      // Step 2: Queue rejected `gene_symbol` on Candidate A; unmount while post-422 GET is in flight.
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_GENE' })
      })
      let flush422: Promise<boolean>
      act(() => {
        flush422 = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      m1.unmount()

      // Step 3: Mount on Candidate B and save B to rev 8 so full wsARev9 (B@7) triggers candidate-scoped predecessor 422 apply.
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        {
          wrapper: makeSubscribedRQWrapper(
            qc,
            wsKey,
            qc.getQueryData<CurationWorkspace>(wsKey)!,
            'candidate-2',
          ),
        },
      )
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = m2.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates.find((c) => c.candidate_id === 'candidate-2')
            ?.projection_ref?.envelope_revision,
        ).toBe(8)
      })

      // Step 4: Resolve predecessor 422 GET with Candidate A at rev 9 (`notes: 'notes3'`).
      await act(async () => {
        delayed422Get.resolve(structuredClone(wsARev9))
        expect(await flush422!).toBe(false)
        expect(await flushB!).toBe(false)
      })

      // Conflict on Candidate A `notes` MUST now reflect rev 9 (`serverValue: 'notes3'`)!
      const conflictAfter = m2.result.current.autosave.getFieldConflict('candidate-1', 'notes')
      expect(conflictAfter).toMatchObject({
        localValue: 'MY_NOTES',
        serverValue: 'notes3',
        needsRefresh: false,
      })

      // Discarding MUST display `'notes3'`, not stale `'notes2'`!
      await act(async () => {
        expect(
          await m2.result.current.autosave.discardFieldConflict('candidate-1', 'notes'),
        ).toBe(true)
      })
      expect(
        qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates.find((c) => c.candidate_id === 'candidate-1')
          ?.draft.fields.find((f) => f.field_key === 'notes')?.value,
      ).toBe('notes3')
      m2.unmount()
    })

    it('schedules autosave automatically when predecessor 422 refresh recovers a needsRefresh sibling field', async () => {
      vi.resetAllMocks()
      const sid = 'session-r26-422-recovers-autosave'
      const wsRev7 = buildTwoCandEnvelopeWs(sid)
      const wsARev8 = structuredClone(wsRev7)
      wsARev8.candidates[0].draft.version = 8
      wsARev8.candidates[0].projection_ref!.envelope_revision = 8
      // `notes` is STILL `'Initial note'` on server rev 8 -> non-overlapping recovery!

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wsKey = ['curation-workspace', sid] as const
      qc.setQueryData(wsKey, structuredClone(wsRev7))

      const delayed422Get = createDeferred<CurationWorkspace>()
      const sentPatches: Array<{ envelope_id: string; field_path: string; expected_revision: number; before: unknown; value: unknown }> = []
      serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
        sentPatches.push({
          envelope_id: req.envelope_id,
          field_path: req.field_path,
          expected_revision: req.expected_revision,
          before: req.before,
          value: req.value,
        })
        if (sentPatches.length === 1) throw { status: 409 } // notes on A -> refresh fails -> needsRefresh: true
        if (sentPatches.length === 2) throw Object.assign(new Error('invalid gene'), { status: 422 }) // gene_symbol on A
        if (req.envelope_id === 'envelope-2') {
          return buildEnvelopePatchResponse({
            workspace: { ...wsRev7, candidates: [wsRev7.candidates[1]] },
            fieldKey: 'gene_symbol',
            fieldPath: 'gene.symbol',
            value: 'SAVED_B',
            before: 'BRCA1',
            previousRevision: 7,
            envelopeRevision: 8,
          })
        }
        return buildEnvelopePatchResponse({
          workspace: { ...wsARev8, candidates: [wsARev8.candidates[0]] },
          fieldKey: 'notes',
          fieldPath: 'notes',
          value: 'RECOVERED_NOTE',
          before: 'Initial note',
          previousRevision: 8,
          envelopeRevision: 9,
        })
      })
      serviceMocks.fetchCurationWorkspace
        .mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => delayed422Get.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: makeSubscribedRQWrapper(qc, wsKey, wsRev7, 'candidate-1') },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'notes', value: 'RECOVERED_NOTE' })
      })
      await act(async () => {
        expect(await m1.result.current.autosave.flush()).toBe(false)
      })
      expect(m1.result.current.autosave.getFieldConflict('candidate-1', 'notes')?.needsRefresh).toBe(true)

      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'BAD_GENE' })
      })
      let flush422: Promise<boolean>
      act(() => {
        flush422 = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      })
      m1.unmount()

      // Remount with short debounce on Candidate B, save B to rev 8.
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 25 }),
          context: useCurationWorkspaceContext(),
        }),
        {
          wrapper: makeSubscribedRQWrapper(
            qc,
            wsKey,
            qc.getQueryData<CurationWorkspace>(wsKey)!,
            'candidate-2',
          ),
        },
      )
      act(() => {
        m2.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
      })
      let flushB: Promise<boolean>
      act(() => {
        flushB = m2.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(
          qc
            .getQueryData<CurationWorkspace>(wsKey)
            ?.candidates.find((c) => c.candidate_id === 'candidate-2')
            ?.projection_ref?.envelope_revision,
        ).toBe(8)
      })

      // Resolve predecessor 422 GET -> recovers `notes` and schedules autosave automatically!
      await act(async () => {
        delayed422Get.resolve(structuredClone(wsARev8))
        expect(await flush422!).toBe(false)
        await flushB!
      })
      await waitFor(() => {
        expect(sentPatches).toHaveLength(4)
      })
      expect(sentPatches[3]).toEqual({
        envelope_id: 'envelope-1',
        field_path: 'notes',
        expected_revision: 8,
        before: 'Initial note',
        value: 'RECOVERED_NOTE',
      })
      expect(m2.result.current.autosave.hasConflictsNow()).toBe(false)
      expect(m2.result.current.autosave.hasPendingEdits).toBe(false)
      m2.unmount()
    })

    it('preserves refresh-failed warning on scoped mount replay when sibling conflict still needs refresh', async () => {
      for (const mode of ['draft', 'envelope'] as const) {
        vi.resetAllMocks()
        const sid = `session-r26-preserve-refresh-warning-${mode}`
        let wsInitial: CurationWorkspace
        if (mode === 'draft') {
          const base = buildWorkspace()
          base.session.session_id = sid
          const candA = structuredClone(base.candidates[0])
          candA.session_id = sid
          const candB = structuredClone(base.candidates[0])
          candB.candidate_id = 'candidate-2'
          candB.session_id = sid
          candB.display_label = 'Candidate 2'
          candB.order = 1
          candB.draft.draft_id = 'draft-2'
          candB.draft.candidate_id = 'candidate-2'
          wsInitial = { ...base, candidates: [candA, candB] }
        } else {
          wsInitial = buildTwoCandEnvelopeWs(sid)
        }

        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const wsKey = ['curation-workspace', sid] as const
        qc.setQueryData(wsKey, structuredClone(wsInitial))

        const delayedSaveB = createDeferred<unknown>()
        if (mode === 'draft') {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementation(async (req) => {
            if (req.candidate_id === 'candidate-1') throw { status: 409 }
            return delayedSaveB.promise as Promise<{
              candidate: CurationWorkspace['candidates'][number]
              draft: CurationWorkspace['candidates'][number]['draft']
              action_log_entry: null
            }>
          })
        } else {
          serviceMocks.patchCurationEnvelopeField.mockImplementation(async (req) => {
            if (req.envelope_id === 'envelope-1') throw { status: 409 }
            return delayedSaveB.promise as Promise<ReturnType<typeof buildEnvelopePatchResponse>>
          })
        }
        serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('offline'))

        const mA = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          { wrapper: makeSubscribedRQWrapper(qc, wsKey, wsInitial, 'candidate-1') },
        )
        act(() => {
          mA.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'MINE_A' })
        })
        await act(async () => {
          expect(await mA.result.current.autosave.flush()).toBe(false)
        })
        const expectedRefreshWarning =
          mode === 'draft'
            ? DRAFT_CONFLICT_REFRESH_FAILED_WARNING
            : ENVELOPE_CONFLICT_REFRESH_FAILED_WARNING
        expect(mA.result.current.autosave.warning).toBe(expectedRefreshWarning)
        mA.unmount()

        const mB = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          {
            wrapper: makeSubscribedRQWrapper(
              qc,
              wsKey,
              qc.getQueryData<CurationWorkspace>(wsKey)!,
              'candidate-2',
            ),
          },
        )
        act(() => {
          mB.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'SAVED_B' })
        })
        let flushB: Promise<boolean>
        act(() => {
          flushB = mB.result.current.autosave.flush()
        })
        await waitFor(() => {
          if (mode === 'draft') {
            expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(2)
          } else {
            expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
          }
        })
        // Unmount before Candidate B's save settles -> buffers scoped pendingAuthoritativeWorkspace.
        mB.unmount()

        await act(async () => {
          if (mode === 'draft') {
            const savedCandB = structuredClone(wsInitial.candidates[1])
            savedCandB.draft.version = 2
            savedCandB.draft.fields.find((f) => f.field_key === 'gene_symbol')!.value = 'SAVED_B'
            delayedSaveB.resolve({
              candidate: savedCandB,
              draft: savedCandB.draft,
              action_log_entry: null,
            })
          } else {
            delayedSaveB.resolve(
              buildEnvelopePatchResponse({
                workspace: { ...wsInitial, candidates: [wsInitial.candidates[1]] },
                fieldKey: 'gene_symbol',
                fieldPath: 'gene.symbol',
                value: 'SAVED_B',
                before: 'BRCA1',
                previousRevision: 7,
                envelopeRevision: 8,
              }),
            )
          }
          await flushB!
        })

        // Remount replays scoped Candidate B save; Candidate A is still needsRefresh: true,
        // so refresh-failed warning MUST be preserved (NOT overwritten by CONFLICT_DECISION_REQUIRED_WARNING)!
        const mC = renderHook(
          () => ({
            autosave: useAutosave({ debounceMs: 60_000 }),
            context: useCurationWorkspaceContext(),
          }),
          {
            wrapper: makeSubscribedRQWrapper(
              qc,
              wsKey,
              qc.getQueryData<CurationWorkspace>(wsKey)!,
              'candidate-1',
            ),
          },
        )
        expect(mC.result.current.autosave.getFieldConflict('candidate-1', 'gene_symbol')).toMatchObject({
          localValue: 'MINE_A',
          needsRefresh: true,
        })
        expect(mC.result.current.autosave.warning).toBe(expectedRefreshWarning)
        expect(mC.result.current.autosave.warning).not.toBe(CONFLICT_DECISION_REQUIRED_WARNING)
        const savedCandidateB = qc
          .getQueryData<CurationWorkspace>(wsKey)
          ?.candidates.find((c) => c.candidate_id === 'candidate-2')
        expect(
          savedCandidateB?.draft.fields.find((f) => f.field_key === 'gene_symbol')?.value,
        ).toBe('SAVED_B')
        if (mode === 'draft') {
          expect(savedCandidateB?.draft.version).toBe(2)
        } else {
          expect(savedCandidateB?.projection_ref?.envelope_revision).toBe(8)
        }
        mC.unmount()
      }
    })
  })

  describe('settled session hub eviction (ALL-1939)', () => {
    it('evicts a settled session hub on clean unmount after completed edits and baselines', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const base = buildWorkspace()
      const savedCandidate = structuredClone(base.candidates[0])
      savedCandidate.draft.version = 2
      savedCandidate.draft.fields[0].value = 'TP53'

      serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce({
        candidate: savedCandidate,
        draft: savedCandidate.draft,
        action_log_entry: null,
      })

      const hook = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(base, qc) },
      )

      expect(getRetainedAutosaveSessionIds(qc)).toEqual(['session-1'])

      act(() => {
        hook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'TP53' })
      })
      await act(async () => {
        expect(await hook.result.current.autosave.flush()).toBe(true)
      })
      expect(getRetainedAutosaveSessionIds(qc)).toEqual(['session-1'])

      hook.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('evicts the previous settled session hub when switching sessions while mounted', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const ws1 = buildWorkspace()
      const ws2: CurationWorkspace = {
        ...buildWorkspace(),
        session: {
          ...buildWorkspace().session,
          session_id: 'session-2',
        },
      }
      const savedCandidate = structuredClone(ws1.candidates[0])
      savedCandidate.draft.version = 2
      savedCandidate.draft.fields[0].value = 'TP53'
      serviceMocks.autosaveCurationCandidateDraft.mockResolvedValueOnce({
        candidate: savedCandidate,
        draft: savedCandidate.draft,
        action_log_entry: null,
      })

      const hook = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(ws1, qc) },
      )

      act(() => {
        hook.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'TP53' })
      })
      await act(async () => {
        expect(await hook.result.current.autosave.flush()).toBe(true)
      })
      expect(getRetainedAutosaveSessionIds(qc)).toEqual(['session-1'])

      act(() => {
        hook.result.current.context.setWorkspace(ws2)
      })
      await waitFor(() => {
        expect(getRetainedAutosaveSessionIds(qc)).toEqual(['session-2'])
      })

      hook.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('retains unresolved conflict state across remount and evicts once resolved and unmounted', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const v1 = buildWorkspace()
      const v2 = structuredClone(v1)
      v2.candidates[0].draft.version = 2
      v2.candidates[0].draft.fields[0].value = 'REMOTE_VAL'

      serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(v1, qc) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LOCAL_VAL' })
      })
      await act(async () => {
        expect(await m1.result.current.autosave.flush()).toBe(false)
      })
      expect(m1.result.current.autosave.hasConflicts).toBe(true)

      const cachedWorkspace = m1.result.current.context.workspace
      m1.unmount()
      // Must NOT evict while unresolved conflict is persisted.
      expect(getRetainedAutosaveSessionIds(qc)).toEqual(['session-1'])

      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(cachedWorkspace, qc) },
      )
      expect(m2.result.current.autosave.hasConflicts).toBe(true)

      await act(async () => {
        expect(await m2.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')).toBe(true)
      })
      expect(m2.result.current.autosave.hasConflicts).toBe(false)

      m2.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('retains hubs during late unmounted saves and evicts once settled and cached remount window closes', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-late-settle'
      const v1: CurationWorkspace = {
        ...buildWorkspace(),
        session: {
          ...buildWorkspace().session,
          session_id: sid,
        },
      }
      const savedCandidate = structuredClone(v1.candidates[0])
      savedCandidate.draft.version = 2
      savedCandidate.draft.fields[0].value = 'LATE_SAVED'

      qc.setQueryData(['curation-workspace', sid], structuredClone(v1))
      const deferredSave = createDeferred<{
        candidate: typeof savedCandidate
        draft: typeof savedCandidate.draft
        action_log_entry: null
      }>()
      serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => deferredSave.promise)

      const m1 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1), qc) },
      )
      act(() => {
        m1.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'LATE_SAVED' })
      })
      let pendingFlush: Promise<boolean>
      act(() => {
        pendingFlush = m1.result.current.autosave.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      })

      m1.unmount()
      // Still in flight -> must stay retained.
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      await act(async () => {
        deferredSave.resolve({
          candidate: savedCandidate,
          draft: savedCandidate.draft,
          action_log_entry: null,
        })
        expect(await pendingFlush!).toBe(true)
      })
      // Buffered authoritative update stays available while React Query still caches the workspace.
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      // Removing the workspace cache entry (as React Query gcTime does) releases the settled hub.
      qc.removeQueries({ queryKey: ['curation-workspace', sid], exact: true })
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('evicts immediately when a superseded late operation settles after the active owner unmounts cleanly', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-late-superseded'
      const v1: CurationWorkspace = {
        ...buildWorkspace(),
        session: {
          ...buildWorkspace().session,
          session_id: sid,
        },
      }
      const v2 = structuredClone(v1)
      v2.candidates[0].draft.version = 2
      v2.candidates[0].draft.fields[0].value = 'V2_SAVED'
      const v3 = structuredClone(v1)
      v3.candidates[0].draft.version = 3
      v3.candidates[0].draft.fields[0].value = 'V3_SAVED'

      const delayedM1Save = createDeferred<{
        candidate: CurationWorkspace['candidates'][number]
        draft: CurationWorkspace['candidates'][number]['draft']
        action_log_entry: null
      }>()
      serviceMocks.autosaveCurationCandidateDraft
        .mockImplementationOnce(() => delayedM1Save.promise)
        .mockResolvedValueOnce({
          candidate: v3.candidates[0],
          draft: v3.candidates[0].draft,
          action_log_entry: null,
        })

      const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(structuredClone(v1), qc),
      })
      act(() => {
        m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'V2_SAVED' })
      })
      let m1Flush: Promise<boolean>
      act(() => {
        m1Flush = m1.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      })
      m1.unmount()

      // Remount with newer v2 workspace, save v3 cleanly, and unmount while M1's older v2 response is still in flight.
      const m2 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(structuredClone(v2), qc),
      })
      act(() => {
        m2.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'V3_SAVED' })
      })
      await act(async () => {
        expect(await m2.result.current.flush()).toBe(true)
      })
      m2.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      // Once M1's stale operation finishes (ignored as stale), hub has no remaining work and evicts immediately.
      await act(async () => {
        delayedM1Save.resolve({
          candidate: v2.candidates[0],
          draft: v2.candidates[0].draft,
          action_log_entry: null,
        })
        await m1Flush!
      })
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('clears retained conflicts and ignores late pre-reset responses on identity reset', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-identity-reset'
      const v1: CurationWorkspace = {
        ...buildWorkspace(),
        session: {
          ...buildWorkspace().session,
          session_id: sid,
        },
      }
      const savedCandidate = structuredClone(v1.candidates[0])
      savedCandidate.draft.version = 2
      savedCandidate.draft.fields[0].value = 'USER_A_SECRET'

      const delayedSave = createDeferred<{
        candidate: typeof savedCandidate
        draft: typeof savedCandidate.draft
        action_log_entry: null
      }>()
      serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => delayedSave.promise)

      const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(structuredClone(v1), qc),
      })
      act(() => {
        m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'USER_A_SECRET' })
      })
      let userAFlush: Promise<boolean>
      act(() => {
        userAFlush = m1.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      })
      m1.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      // Simulate App.tsx identity reset on logout / user switch.
      notifyQueryClientReset(qc)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])

      // Even if User B opens the same session ID before User A's pre-reset request fails,
      // User A's late failure must NOT leak edits, warnings, or conflicts into User B's hub.
      const userB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1), qc) },
      )
      await act(async () => {
        delayedSave.reject(new Error('Network error after logout'))
        await userAFlush!
      })
      // Must NOT retry draft autosave mutations after identity reset (1 initial call only).
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      expect(userB.result.current.autosave.hasPendingEdits).toBe(false)
      expect(userB.result.current.autosave.hasConflicts).toBe(false)
      expect(userB.result.current.autosave.warning).toBeNull()
      expect(userB.result.current.context.workspace.candidates[0].draft.fields[0].value).toBe('BRCA1')

      userB.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])

      // Direct clearAutosaveSessionHubs call is also safe when already empty.
      clearAutosaveSessionHubs(qc)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('stops draft transport retries immediately after identity reset even when no new owner has mounted', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-no-retry-after-reset'
      const v1: CurationWorkspace = {
        ...buildWorkspace(),
        session: { ...buildWorkspace().session, session_id: sid },
      }
      const delayedSave = createDeferred<never>()
      serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => delayedSave.promise)

      const userA = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(structuredClone(v1), qc),
      })
      act(() => {
        userA.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'USER_A_RETRY_SECRET' })
      })
      let userAFlush: Promise<boolean>
      act(() => {
        userAFlush = userA.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      })
      userA.unmount()

      // Clear identity with NO subsequent mount for the session.
      notifyQueryClientReset(qc)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])

      await act(async () => {
        delayedSave.reject(new Error('Transient network failure'))
        expect(await userAFlush!).toBe(false)
      })
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('evicts settled hubs and unsubscribes QueryCache when workspace cache is removed before late settlement (draft & envelope)', async () => {
      for (const isEnvelope of [false, true]) {
        vi.resetAllMocks()
        const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
        const sid = isEnvelope ? 'session-cache-first-env' : 'session-cache-first-draft'
        const base = isEnvelope ? buildEnvelopeWorkspace({}) : buildWorkspace()
        const v1: CurationWorkspace = {
          ...base,
          session: { ...base.session, session_id: sid },
        }
        const savedCandidate = structuredClone(v1.candidates[0])
        savedCandidate.draft.version = 2
        savedCandidate.draft.fields[0].value = 'LATE_AFTER_GC'

        qc.setQueryData(['curation-workspace', sid], structuredClone(v1))
        const deferredSave = createDeferred<unknown>()
        if (isEnvelope) {
          serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => deferredSave.promise)
        } else {
          serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => deferredSave.promise)
        }

        const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
          wrapper: createWrapper(structuredClone(v1), qc),
        })
        act(() => {
          m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'LATE_AFTER_GC' })
        })
        let flushPromise: Promise<boolean>
        act(() => {
          flushPromise = m1.result.current.flush()
        })
        await waitFor(() => {
          if (isEnvelope) {
            expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(1)
          } else {
            expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
          }
        })
        m1.unmount()

        // Remove workspace from React Query cache WHILE the unmounted save is still in flight.
        qc.removeQueries({ queryKey: ['curation-workspace', sid], exact: true })
        expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

        // Once the late save settles, the hub and QueryCache listener must be evicted immediately.
        await act(async () => {
          if (isEnvelope) {
            deferredSave.resolve(
              buildEnvelopePatchResponse({
                workspace: v1,
                value: 'LATE_AFTER_GC',
                before: 'BRCA1',
                previousRevision: 7,
                envelopeRevision: 8,
              }),
            )
          } else {
            deferredSave.resolve({
              candidate: savedCandidate,
              draft: savedCandidate.draft,
              action_log_entry: null,
            })
          }
          expect(await flushPromise!).toBe(true)
        })
        expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
      }
    })

    it('keeps the newly mounted owner hub retained during buffered handoff replay', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-replay-retains-owner'
      const v1: CurationWorkspace = {
        ...buildWorkspace(),
        session: { ...buildWorkspace().session, session_id: sid },
      }
      const savedCandidate = structuredClone(v1.candidates[0])
      savedCandidate.draft.version = 2
      savedCandidate.draft.fields[0].value = 'REPLAYED_VALUE'

      const deferredSave = createDeferred<{
        candidate: typeof savedCandidate
        draft: typeof savedCandidate.draft
        action_log_entry: null
      }>()
      serviceMocks.autosaveCurationCandidateDraft.mockImplementationOnce(() => deferredSave.promise)

      const m1 = renderHook(() => useAutosave({ debounceMs: 60_000 }), {
        wrapper: createWrapper(structuredClone(v1), qc),
      })
      act(() => {
        m1.result.current.queueFieldChange({ field_key: 'gene_symbol', value: 'REPLAYED_VALUE' })
      })
      let m1Flush: Promise<boolean>
      act(() => {
        m1Flush = m1.result.current.flush()
      })
      await waitFor(() => {
        expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
      })
      m1.unmount()

      await act(async () => {
        deferredSave.resolve({
          candidate: savedCandidate,
          draft: savedCandidate.draft,
          action_log_entry: null,
        })
        expect(await m1Flush!).toBe(true)
      })

      // Remounting replays the buffered save AND keeps the active owner's hub registered until unmount.
      const m2 = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1), qc) },
      )
      expect(m2.result.current.context.workspace.candidates[0].draft.fields[0].value).toBe('REPLAYED_VALUE')
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      m2.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })

    it('blocks queued discards, failed conflict refreshes, and direct envelope edits from leaking across identity reset', async () => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const sid = 'session-cross-user-isolation'
      const v1: CurationWorkspace = {
        ...buildEnvelopeWorkspace({}),
        session: { ...buildEnvelopeWorkspace({}).session, session_id: sid },
      }
      const v2Remote = structuredClone(v1)
      v2Remote.candidates[0].projection_ref!.envelope_revision = 8
      v2Remote.candidates[0].draft.fields[0].value = 'USER_A_SERVER_VALUE'

      // 1) Establish an actual unresolved conflict on User A, queue a confirm + discard, then reset identity.
      serviceMocks.patchCurationEnvelopeField.mockRejectedValueOnce({ status: 409 })
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(v2Remote)

      const userA = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1), qc) },
      )
      act(() => {
        userA.result.current.autosave.queueFieldChange({ field_key: 'gene_symbol', value: 'USER_A_LOCAL' })
      })
      await act(async () => {
        expect(await userA.result.current.autosave.flush()).toBe(false)
      })
      expect(userA.result.current.autosave.hasConflicts).toBe(true)

      const confirmDeferred = createDeferred<never>()
      serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => confirmDeferred.promise)
      let confirmPromise: Promise<boolean>
      let discardPromise: Promise<boolean>
      act(() => {
        confirmPromise = userA.result.current.autosave.confirmFieldConflict('candidate-1', 'gene_symbol')
      })
      await waitFor(() => {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(2)
      })
      act(() => {
        discardPromise = userA.result.current.autosave.discardFieldConflict('candidate-1', 'gene_symbol')
      })

      userA.unmount()
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([sid])

      notifyQueryClientReset(qc)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])

      // User B mounts the same session ID and also gets a legitimate conflict decision warning.
      const userB = renderHook(
        () => ({
          autosave: useAutosave({ debounceMs: 60_000 }),
          context: useCurationWorkspaceContext(),
        }),
        { wrapper: createWrapper(structuredClone(v1), qc) },
      )

      // User A's confirm fails (409) and queued discard runs -> must NOT inject User A's value or warning into User B.
      serviceMocks.fetchCurationWorkspace.mockRejectedValueOnce(new Error('401 after logout'))
      await act(async () => {
        confirmDeferred.reject({ status: 409 })
        await confirmPromise!
        await discardPromise!
      })
      expect(userB.result.current.context.workspace.candidates[0].draft.fields[0].value).toBe('BRCA1')
      expect(userB.result.current.autosave.hasConflicts).toBe(false)
      expect(userB.result.current.autosave.warning).toBeNull()

      // 2) Direct submitEnvelopeEdit settling after identity reset must not trigger workspace fetch or recreate hub.
      const directPatchDeferred = createDeferred<ReturnType<typeof buildEnvelopePatchResponse>>()
      serviceMocks.patchCurationEnvelopeField.mockImplementationOnce(() => directPatchDeferred.promise)
      let directSubmit: Promise<void>
      let concurrentFlush: Promise<boolean>
      act(() => {
        directSubmit = userB.result.current.autosave.submitEnvelopeEdit('candidate-1', {
          fieldPath: 'gene.symbol',
          operation: 'replace',
          before: 'BRCA1',
          value: 'DIRECT_EDIT',
        })
      })
      await waitFor(() => {
        expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledTimes(3)
      })
      act(() => {
        concurrentFlush = userB.result.current.autosave.flush()
      })
      userB.unmount()
      notifyQueryClientReset(qc)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])

      const fetchesBeforeResolve = serviceMocks.fetchCurationWorkspace.mock.calls.length
      await act(async () => {
        directPatchDeferred.resolve(
          buildEnvelopePatchResponse({
            workspace: v1,
            value: 'DIRECT_EDIT',
            before: 'BRCA1',
            previousRevision: 7,
            envelopeRevision: 8,
          }),
        )
        await directSubmit!
        // A caller awaiting flush() before identity reset must receive false so it never triggers post-reset follow-ups.
        expect(await concurrentFlush!).toBe(false)
      })
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(fetchesBeforeResolve)
      expect(getRetainedAutosaveSessionIds(qc)).toEqual([])
    })
  })
})
