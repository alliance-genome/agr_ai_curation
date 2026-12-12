import { afterEach, describe, expect, it, vi } from 'vitest'

import type { CurationWorkspace, DomainEnvelopeReviewRowsResponse } from '@/features/curation/types'
import {
  buildCurationWorkspaceEnvelopeReviewRowsRequests,
  buildDomainEnvelopeReviewRowsPath,
  bulkAcceptCurationCandidates,
  submitCurationCandidateDecision,
  fetchCurationWorkspace,
  buildFlowRunSetAsideRecordsPath,
  CurationWorkspaceRequestError,
  createCurationBenchmarkSnapshot,
  executeCurationSubmission,
  retryCurationSubmission,
  fetchBenchmarkDestinations,
  fetchCurationCVOptions,
  fetchCurationWorkspaceEnvelopeReviewRows,
  fetchDomainEnvelopeReviewRows,
  fetchSubmissionPreview,
  handoffCurationBenchmarkSnapshot,
  retryCurationBenchmarkHandoff,
  patchCurationEnvelopeField,
} from './curationWorkspaceService'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

function buildWorkspace(): CurationWorkspace {
  return {
    entity_tags: [],
    review_rows: [],
    session: {
      session_id: 'session-1',
      status: 'in_progress',
      adapter: {
        adapter_key: 'domain-pack',
        display_label: 'Domain pack',
        metadata: {},
      },
      document: {
        document_id: 'document-1',
        files: [singleMainPdfFile({ documentId: 'document-1' })],
        title: 'Envelope workspace',
      },
      progress: {
        total_candidates: 3,
        reviewed_candidates: 0,
        pending_candidates: 3,
        accepted_candidates: 0,
        rejected_candidates: 0,
        manual_candidates: 0,
      },
      prepared_at: '2026-05-10T12:00:00Z',
      warnings: [],
      tags: [],
      session_version: 1,
      extraction_results: [],
    },
    candidates: [
      {
        candidate_id: 'candidate-gene',
        session_id: 'session-1',
        source: 'extracted',
        status: 'pending',
        order: 0,
        adapter_key: 'domain-pack',
        projection_ref: {
          envelope_id: 'env gene',
          object_id: 'gene-1',
          envelope_revision: 2,
        },
        draft: {
          draft_id: 'draft-gene',
          candidate_id: 'candidate-gene',
          adapter_key: 'domain-pack',
          version: 1,
          fields: [],
          created_at: '2026-05-10T12:00:00Z',
          updated_at: '2026-05-10T12:00:00Z',
          metadata: {},
        },
        evidence_anchors: [],
        created_at: '2026-05-10T12:00:00Z',
        updated_at: '2026-05-10T12:00:00Z',
        metadata: {},
      },
      {
        candidate_id: 'candidate-allele',
        session_id: 'session-1',
        source: 'extracted',
        status: 'pending',
        order: 1,
        adapter_key: 'domain-pack',
        projection_ref: {
          envelope_id: 'env gene',
          object_id: 'allele-1',
          envelope_revision: 2,
        },
        draft: {
          draft_id: 'draft-allele',
          candidate_id: 'candidate-allele',
          adapter_key: 'domain-pack',
          version: 1,
          fields: [],
          created_at: '2026-05-10T12:00:00Z',
          updated_at: '2026-05-10T12:00:00Z',
          metadata: {},
        },
        evidence_anchors: [],
        created_at: '2026-05-10T12:00:00Z',
        updated_at: '2026-05-10T12:00:00Z',
        metadata: {},
      },
      {
        candidate_id: 'candidate-chemical',
        session_id: 'session-1',
        source: 'extracted',
        status: 'pending',
        order: 2,
        adapter_key: 'domain-pack',
        projection_ref: {
          envelope_id: 'env-chemical',
          object_id: 'chemical-1',
          envelope_revision: 1,
        },
        draft: {
          draft_id: 'draft-chemical',
          candidate_id: 'candidate-chemical',
          adapter_key: 'domain-pack',
          version: 1,
          fields: [],
          created_at: '2026-05-10T12:00:00Z',
          updated_at: '2026-05-10T12:00:00Z',
          metadata: {},
        },
        evidence_anchors: [],
        created_at: '2026-05-10T12:00:00Z',
        updated_at: '2026-05-10T12:00:00Z',
        metadata: {},
      },
    ],
    evidence_anchor_projections: [],
    validation_summary_projections: [],
    active_candidate_id: null,
    queue_context: null,
    action_log: [],
    submission_history: [],
    saved_view_context: null,
  }
}

function reviewRowsResponse(
  envelopeId: string,
  envelopeRevision: number,
): DomainEnvelopeReviewRowsResponse {
  return {
    envelope_id: envelopeId,
    envelope_revision: envelopeRevision,
    row_count: 0,
    rows: [],
  }
}

function jsonResponse(payload: unknown, init: ResponseInit = {}) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      'Content-Type': 'application/json',
    },
    ...init,
  })
}

describe('curationWorkspaceService envelope review rows', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('uses exactly one HTTP request for opening, accepting, rejecting, and batch accepting', async () => {
    const workspace = buildWorkspace()
    const fetch = vi.fn().mockResolvedValueOnce(jsonResponse({ workspace }))
    vi.stubGlobal('fetch', fetch)
    expect(await fetchCurationWorkspace('session-1')).toEqual(workspace)
    expect(fetch).toHaveBeenCalledTimes(1)
    for (const action of ['accept', 'reject'] as const) {
      fetch.mockClear().mockResolvedValueOnce(jsonResponse({}))
      await submitCurationCandidateDecision({ session_id: 'session-1', candidate_id: 'a', action })
      expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/curation-workspace/candidates/a/decision',
        expect.objectContaining({ method: 'POST' }))
    }
    fetch.mockClear().mockResolvedValueOnce(jsonResponse({}))
    const timestamps = { a: workspace.candidates[0].updated_at, b: workspace.candidates[1].updated_at }
    await bulkAcceptCurationCandidates('session-1', timestamps)
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/curation-workspace/sessions/session-1/bulk-accept',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ expected_updated_at: timestamps }) }))
  })

  it('builds the persisted domain-envelope review-row endpoint path', () => {
    expect(buildDomainEnvelopeReviewRowsPath({
      envelope_id: 'env gene',
      envelope_revision: 2,
    })).toBe('/api/curation-workspace/domain-envelopes/env%20gene/review-rows?revision=2')

    expect(buildDomainEnvelopeReviewRowsPath({
      envelope_id: 'env-gene',
      envelope_revision: null,
    })).toBe('/api/curation-workspace/domain-envelopes/env-gene/review-rows')
  })

  it('deduplicates envelope review-row requests by envelope and revision', () => {
    expect(buildCurationWorkspaceEnvelopeReviewRowsRequests(buildWorkspace())).toEqual([
      {
        envelope_id: 'env gene',
        envelope_revision: 2,
      },
      {
        envelope_id: 'env-chemical',
        envelope_revision: 1,
      },
    ])
  })

  it('fetches domain-envelope review rows with credentials', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify(reviewRowsResponse('env gene', 2)), {
          status: 200,
          headers: {
            'Content-Type': 'application/json',
          },
        }),
      ),
    )

    await fetchDomainEnvelopeReviewRows({
      envelope_id: 'env gene',
      envelope_revision: 2,
    })

    const [url, init] = vi.mocked(global.fetch).mock.calls[0]
    expect(String(url)).toBe('/api/curation-workspace/domain-envelopes/env%20gene/review-rows?revision=2')
    expect(init?.credentials).toBe('include')
  })

  it('fetches each envelope revision needed by a workspace projection set', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)

        if (url.includes('env%20gene')) {
          return new Response(JSON.stringify(reviewRowsResponse('env gene', 2)), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }

        if (url.includes('env-chemical')) {
          return new Response(JSON.stringify(reviewRowsResponse('env-chemical', 1)), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }

        throw new Error(`Unexpected request: ${url}`)
      }),
    )

    const responses = await fetchCurationWorkspaceEnvelopeReviewRows(buildWorkspace())

    expect(responses.map((response) => response.envelope_id)).toEqual([
      'env gene',
      'env-chemical',
    ])
    expect(vi.mocked(global.fetch)).toHaveBeenCalledTimes(2)
  })

  it('preserves the HTTP status on workspace request failures', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse(
        { detail: 'Draft version conflict' },
        { status: 409 },
      )),
    )

    const error = await fetchDomainEnvelopeReviewRows({
      envelope_id: 'env-gene',
      envelope_revision: 2,
    }).catch((requestError: unknown) => requestError)

    expect(error).toBeInstanceOf(CurationWorkspaceRequestError)
    expect(error).toMatchObject({
      status: 409,
      message: 'Draft version conflict',
    })
  })

  it('carries the snapshot refusal code and message', async () => {
    const message = 'This review quotes a supplement. A Benchmark snapshot can only hold evidence from the main paper.'
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse(
        { detail: { error: 'snapshot_quotes_supplement', message } },
        { status: 422 },
      )),
    )

    const error = await createCurationBenchmarkSnapshot('session-1', 'env-1', { expected_revision: 1 })
      .catch((requestError: unknown) => requestError)

    expect(error).toMatchObject({ status: 422, code: 'snapshot_quotes_supplement', message })
  })

  it('has no code for a refusal without one', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ detail: 'Draft version conflict' }, { status: 409 })))

    const error = await fetchDomainEnvelopeReviewRows({ envelope_id: 'env-gene', envelope_revision: 2 })
      .catch((requestError: unknown) => requestError)

    expect(error).toMatchObject({ status: 409, code: null })
  })

  it('sends explicit envelope field patch operations unchanged', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({
          accepted: true,
          envelope_id: 'env gene',
          previous_revision: 2,
          envelope_revision: 3,
          object_id: 'gene-1',
          object_type: 'gene',
          field_path: 'gene.symbol',
          operation: 'replace',
          before: 'abc',
          value: 'def',
          projection_ref: {
            envelope_id: 'env gene',
            object_id: 'gene-1',
            envelope_revision: 3,
          },
          candidates: [],
          session: null,
          action_log_entry: null,
          history_event_ids: ['history-1'],
        }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )

    await patchCurationEnvelopeField({
      session_id: 'session-1',
      envelope_id: 'env gene',
      expected_revision: 2,
      object_id: 'gene-1',
      field_path: 'gene.symbol',
      operation: 'replace',
      before: 'abc',
      value: 'def',
      patch_id: 'patch-1',
    })

    const [url, init] = vi.mocked(global.fetch).mock.calls[0]
    expect(String(url)).toBe('/api/curation-workspace/sessions/session-1/envelopes/env%20gene/field')
    expect(JSON.parse(String(init?.body))).toEqual({
      session_id: 'session-1',
      envelope_id: 'env gene',
      expected_revision: 2,
      object_id: 'gene-1',
      field_path: 'gene.symbol',
      operation: 'replace',
      before: 'abc',
      value: 'def',
      patch_id: 'patch-1',
    })
  })

  it('fetches binding-scoped CV options with encoded session, envelope, object, and field path', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({
      envelope_revision: 7,
      options: [
        {
          candidate_key: 'cand-key-1',
          label: 'is_implicated_in',
          details: { term_name: 'is_implicated_in', vocabulary: 'Disease Relation', internal_id: 12 },
        },
      ],
    })))

    const result = await fetchCurationCVOptions({
      sessionId: 'session 1',
      envelopeId: 'env/1',
      objectId: 'obj-1',
      fieldPath: 'disease_relation',
    })

    expect(result).toEqual({
      envelope_revision: 7,
      options: [
        {
          candidate_key: 'cand-key-1',
          label: 'is_implicated_in',
          details: { term_name: 'is_implicated_in', vocabulary: 'Disease Relation', internal_id: 12 },
        },
      ],
    })
    const [url, init] = vi.mocked(global.fetch).mock.calls[0]
    expect(String(url)).toBe(
      '/api/curation-workspace/sessions/session%201/envelopes/env%2F1/cv-options?object_id=obj-1&field_path=disease_relation',
    )
    expect(init?.method).toBe('GET')
  })

  it('sends candidate_key atomic replace_identity patches cleanly without manual before/value', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({
      accepted: true,
      envelope_id: 'env-1',
      previous_revision: 7,
      envelope_revision: 8,
      object_id: 'obj-1',
      field_path: 'disease_relation.name',
      operation: 'replace_identity',
      projection_ref: {
        envelope_id: 'env-1',
        envelope_revision: 8,
        object_id: 'obj-1',
        field_paths: ['disease_relation.name'],
      },
      validation_findings: [],
      errors: [],
    })))

    await patchCurationEnvelopeField({
      session_id: 'session-1',
      envelope_id: 'env-1',
      expected_revision: 7,
      object_id: 'obj-1',
      field_path: 'disease_relation',
      operation: 'replace_identity',
      candidate_key: 'cand-key-1',
    })

    const [, init] = vi.mocked(global.fetch).mock.calls[0]
    expect(JSON.parse(String(init?.body))).toEqual({
      session_id: 'session-1',
      envelope_id: 'env-1',
      expected_revision: 7,
      object_id: 'obj-1',
      field_path: 'disease_relation',
      operation: 'replace_identity',
      candidate_key: 'cand-key-1',
    })
  })
})

describe('curationWorkspaceService benchmark snapshot requests', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('fetches non-secret configured destinations', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
      destinations: [{ destination_id: 'portal', label: 'Alliance Benchmark' }],
    }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(fetchBenchmarkDestinations()).resolves.toEqual({
      destinations: [{ destination_id: 'portal', label: 'Alliance Benchmark' }],
    })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/benchmark-destinations',
      expect.objectContaining({ credentials: 'include' }),
    )
  })

  it('posts the displayed envelope revision and opaque destination ID', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        snapshot_id: 'snapshot-1',
        schema_version: 'curation-benchmark-snapshot/v1',
        envelope_revision: 4,
        envelope_digest: 'sha256:digest',
        download_path: '/api/curation-workspace/benchmark-snapshots/snapshot-1/download',
      }))
      .mockResolvedValueOnce(jsonResponse({
        handoff_id: 'handoff-1',
        snapshot_id: 'snapshot-1',
        destination_id: 'portal',
        status: 'unknown',
      }))
    vi.stubGlobal('fetch', fetchMock)

    const snapshot = await createCurationBenchmarkSnapshot('session 1', 'env 1', {
      expected_revision: 4,
    })
    await handoffCurationBenchmarkSnapshot(snapshot.snapshot_id, { destination_id: 'portal' })

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      '/api/curation-workspace/sessions/session%201/envelopes/env%201/benchmark-snapshots',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
        body: JSON.stringify({ expected_revision: 4 }),
      }),
    )
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      '/api/curation-workspace/benchmark-snapshots/snapshot-1/handoffs',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
        body: JSON.stringify({ destination_id: 'portal' }),
      }),
    )
  })

  it('uses the explicit retry endpoint once without resubmitting failed requests', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: 'Already in progress' }, { status: 409 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(retryCurationBenchmarkHandoff('original snapshot', { destination_id: 'portal' })).rejects.toThrow()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/benchmark-snapshots/original%20snapshot/handoffs/retry',
      expect.objectContaining({ credentials: 'include', method: 'POST', body: JSON.stringify({ destination_id: 'portal' }) }),
    )
  })
})

describe('curationWorkspaceService submission requests', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('posts envelope revision checks when fetching submission readiness', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        submission: {
          submission_id: 'submission-1',
          session_id: 'session-1',
          adapter_key: 'gene',
          mode: 'export',
          target_key: 'review_export_bundle',
          status: 'export_ready',
          readiness: [],
          payload: null,
          requested_at: '2026-05-10T12:00:00Z',
          validation_errors: [],
          warnings: [],
          submission_state: {},
          target_result_history: [],
        },
      })
    )
    vi.stubGlobal('fetch', fetchMock)

    await fetchSubmissionPreview({
      session_id: 'session-1',
      mode: 'export',
      target_key: 'review_export_bundle',
      include_payload: true,
      expected_envelope_revisions: {
        'envelope-1': 7,
      },
    })

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/sessions/session-1/submission-preview',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
        body: JSON.stringify({
          session_id: 'session-1',
          mode: 'export',
          target_key: 'review_export_bundle',
          include_payload: true,
          expected_envelope_revisions: {
            'envelope-1': 7,
          },
        }),
      }),
    )
  })

  it('rejects a ready confirmation without a server proof', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
      confirmation_summary: { groups: [{ fields: [{ label: 'Reference', value: 'A' }] }] },
      submission: { status: 'preview_ready', payload: { candidate_ids: ['candidate-1'] } },
    })))
    await expect(fetchSubmissionPreview({
      session_id: 'session-1',
      mode: 'direct_submit',
      include_payload: true,
    })).rejects.toThrow(/Re-check the preview/)
  })

  it('posts direct submission requests to the session submit endpoint', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        submission: {
          submission_id: 'submission-1',
          session_id: 'session-1',
          adapter_key: 'gene',
          mode: 'direct_submit',
          target_key: 'review_export_bundle',
          status: 'accepted',
          readiness: [],
          payload: null,
          requested_at: '2026-05-10T12:00:00Z',
          validation_errors: [],
          warnings: [],
          submission_state: {},
          target_result_history: [],
        },
        session: {
          session_id: 'session-1',
          status: 'submitted',
          adapter: {
            adapter_key: 'gene',
            metadata: {},
          },
          document: {
            document_id: 'document-1',
            title: 'Document',
          },
          progress: {
            total_candidates: 1,
            reviewed_candidates: 1,
            pending_candidates: 0,
            accepted_candidates: 1,
            rejected_candidates: 0,
            manual_candidates: 0,
          },
          prepared_at: '2026-05-10T11:00:00Z',
          warnings: [],
          tags: [],
          session_version: 2,
          extraction_results: [],
        },
        action_log_entry: {
          action_id: 'action-1',
          session_id: 'session-1',
          action_type: 'submission_executed',
          actor_type: 'user',
          occurred_at: '2026-05-10T12:00:01Z',
          changed_field_keys: [],
          evidence_anchor_ids: [],
          metadata: {},
        },
      })
    )
    vi.stubGlobal('fetch', fetchMock)

    await executeCurationSubmission({
      session_id: 'session-1',
      idempotency_key: 'submission-1',
      preview_proof: 'proof-1',
      target_key: 'review_export_bundle',
      candidate_ids: ['candidate-1'],
      mode: 'direct_submit',
      expected_envelope_revisions: {
        'envelope-1': 7,
      },
    })

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/sessions/session-1/submit',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
        body: JSON.stringify({
          session_id: 'session-1',
          idempotency_key: 'submission-1',
          preview_proof: 'proof-1',
          target_key: 'review_export_bundle',
          candidate_ids: ['candidate-1'],
          mode: 'direct_submit',
          expected_envelope_revisions: {
            'envelope-1': 7,
          },
        }),
      }),
    )
  })

  it('posts retry submission requests to the session submission retry endpoint', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        submission: {
          submission_id: 'submission-1',
          session_id: 'session-1',
          adapter_key: 'topic_entity_tag',
          mode: 'direct_submit',
          target_key: 'abc_topic_entity_tag_validate',
          status: 'accepted',
          readiness: [],
          payload: null,
          requested_at: '2026-05-10T12:00:00Z',
          completed_at: '2026-05-10T12:00:05Z',
          external_reference: '5234602',
          response_message: 'Topic entity tag 5234602 is already up to date in ABC (unchanged).',
          validation_errors: [],
          warnings: [],
          submission_state: { outcome: 'unchanged', topic_entity_tag_id: 5234602 },
          target_result_history: [],
        },
        action_log_entry: {
          action_id: 'action-retry-1',
          session_id: 'session-1',
          action_type: 'submission_retried',
          actor_type: 'user',
          occurred_at: '2026-05-10T12:00:05Z',
          changed_field_keys: [],
          evidence_anchor_ids: [],
          metadata: {},
        },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const result = await retryCurationSubmission('session-1', {
      submission_id: 'submission-1',
      expected_envelope_revisions: { 'envelope-1': 7 },
    })

    expect(result.submission.status).toBe('accepted')
    expect(result.submission.external_reference).toBe('5234602')
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/curation-workspace/sessions/session-1/submissions/submission-1/retry',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
        body: JSON.stringify({
          submission_id: 'submission-1',
          expected_envelope_revisions: { 'envelope-1': 7 },
        }),
      }),
    )
  })

  it('surfaces a preview conflict without repeating the send', async () => {
    const detail = { error: 'submission_preview_conflict', message: 'Refresh the submission preview.' }
    const fetchMock = vi.fn(async () => jsonResponse({ detail }, { status: 409 }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(executeCurationSubmission({
      session_id: 'session-1',
      idempotency_key: 'submission-1',
      preview_proof: 'proof-1',
      target_key: 'abc_topic_entity_tag_validate',
    })).rejects.toMatchObject({ status: 409, code: detail.error, message: detail.message })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('preserves structured validation_errors on HTTP 400 direct-submit failures', async () => {
    const blocker = 'This paper is not yet in the ORG1 corpus in ABC.'
    const fetchMock = vi.fn(async () =>
      jsonResponse(
        {
          detail: {
            message: blocker,
            validation_errors: [blocker],
          },
        },
        { status: 400 },
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    let caughtError: unknown = null
    try {
      await executeCurationSubmission({
        session_id: 'session-1',
        idempotency_key: 'submission-1',
        preview_proof: 'proof-1',
        target_key: 'abc_topic_entity_tag_validate',
        candidate_ids: ['candidate-1'],
        mode: 'direct_submit',
      })
    } catch (error) {
      caughtError = error
    }

    expect(caughtError).toBeInstanceOf(CurationWorkspaceRequestError)
    const requestError = caughtError as CurationWorkspaceRequestError
    expect(requestError.status).toBe(400)
    expect(requestError.message).toBe(blocker)
    expect(requestError.validationErrors).toEqual([blocker])
  })

  it('builds the read-only set-aside records path for one run and document', () => {
    expect(buildFlowRunSetAsideRecordsPath('run/1', 'doc-1')).toBe(
      '/api/curation-workspace/flow-runs/run%2F1/set-aside-records?document_id=doc-1',
    )
  })
})
